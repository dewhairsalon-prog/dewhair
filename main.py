import os
import secrets
import psycopg2
import psycopg2.extras
import hmac
import json
import io
import urllib.parse
import urllib.request
import calendar
import hashlib
from markupsafe import escape
from datetime import datetime, timedelta
from pytz import timezone
from functools import wraps
from flask import (
    Flask, request, redirect, url_for, session, render_template_string, jsonify, send_file, g
)

app = Flask(__name__)
APP_BUILD_VERSION = "2026-11-20-v15"  # 每次交付新文件都手动改一下这行，方便部署后一眼确认版本对不对
app.secret_key = os.environ.get("FLASK_SECRET_KEY", secrets.token_hex(32))
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "123456")

# 设置马来西亚实时时区
MY_TZ = timezone('Asia/Kuala_Lumpur')

def get_current_time():
    return datetime.now(MY_TZ).strftime("%Y-%m-%d %H:%M:%S")

def get_current_date():
    return datetime.now(MY_TZ).strftime("%Y-%m-%d")

# ==========================================
# PostgreSQL 数据库连接配置 (完美适配 Render + PgBouncer 事务池)
# ==========================================
DATABASE_URL = os.environ.get("DATABASE_URL")

def get_db():
    # 同一次请求内复用同一个数据库连接，避免每次调用都新开一个连接却从不关闭（连接泄漏）
    if "db_conn" not in g:
        if DATABASE_URL:
            # 兼容 PgBouncer 事务模式及参数解析
            g.db_conn = psycopg2.connect(DATABASE_URL, cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            g.db_conn = psycopg2.connect("dbname=salon user=postgres password=postgres", cursor_factory=psycopg2.extras.RealDictCursor)
    return g.db_conn

@app.teardown_appcontext
def close_db_connection(exception=None):
    conn = g.pop("db_conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass

SCHEMA_VERSION = "4"  # 每次改动数据库结构（新增表/字段）时手动加 1，才会触发下面完整的建表流程重跑一次

def init_db():
    # 快速检查：如果数据库已经初始化过同一版本的结构，直接跳过下面一大串建表/加字段的 SQL，
    # 大幅缩短每次从休眠中重启时的冷启动时间（不用每次重启都对着 Supabase 跑 20 多条 DDL）
    with get_db() as conn:
        with conn.cursor() as cursor:
            try:
                cursor.execute("SELECT value FROM settings WHERE key = 'schema_version'")
                row = cursor.fetchone()
                if row and row["value"] == SCHEMA_VERSION:
                    return
            except Exception:
                conn.rollback()  # settings 表可能还不存在（全新数据库），走下面完整初始化流程

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS services (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    category_type TEXT NOT NULL,
                    sub_category TEXT NOT NULL,
                    price DOUBLE PRECISION NOT NULL,
                    duration INTEGER DEFAULT 30,
                    credit_value DOUBLE PRECISION DEFAULT 0.0
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS stylists (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    title TEXT NOT NULL
                );
            """)
            # 兼容旧库：补上佣金方式与佣金数值字段
            cursor.execute("ALTER TABLE stylists ADD COLUMN IF NOT EXISTS commission_type TEXT DEFAULT 'percent'")
            cursor.execute("ALTER TABLE stylists ADD COLUMN IF NOT EXISTS commission_value DOUBLE PRECISION DEFAULT 0.0")
            cursor.execute("ALTER TABLE stylists ADD COLUMN IF NOT EXISTS rank_name TEXT DEFAULT ''")
            cursor.execute("ALTER TABLE services ADD COLUMN IF NOT EXISTS stock_qty INTEGER")
            cursor.execute("ALTER TABLE services ADD COLUMN IF NOT EXISTS bookable_online BOOLEAN DEFAULT TRUE")
            cursor.execute("ALTER TABLE services ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS service_categories (
                    id SERIAL PRIMARY KEY,
                    name TEXT UNIQUE NOT NULL
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS staff_ranks (
                    id SERIAL PRIMARY KEY,
                    name TEXT UNIQUE NOT NULL,
                    commission_type TEXT DEFAULT 'percent',
                    commission_value DOUBLE PRECISION DEFAULT 0.0
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS customers (
                    id SERIAL PRIMARY KEY,
                    name TEXT NOT NULL,
                    phone TEXT UNIQUE NOT NULL,
                    token TEXT UNIQUE NOT NULL,
                    credits DOUBLE PRECISION DEFAULT 0.0
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS orders (
                    id SERIAL PRIMARY KEY,
                    order_no TEXT UNIQUE NOT NULL,
                    customer_id INTEGER NOT NULL,
                    total_amount DOUBLE PRECISION NOT NULL,
                    payment_details TEXT NOT NULL,
                    status TEXT DEFAULT 'NORMAL',
                    remark TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(customer_id) REFERENCES customers(id)
                );
            """)
            cursor.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS discount_percent DOUBLE PRECISION DEFAULT 0.0")
            cursor.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS discount_type TEXT DEFAULT 'percent'")
            cursor.execute("ALTER TABLE orders ADD COLUMN IF NOT EXISTS discount_amount DOUBLE PRECISION DEFAULT 0.0")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS order_items (
                    id SERIAL PRIMARY KEY,
                    order_id INTEGER NOT NULL,
                    item_name TEXT NOT NULL,
                    price DOUBLE PRECISION NOT NULL,
                    qty INTEGER DEFAULT 1,
                    staff_name TEXT DEFAULT '',
                    commission DOUBLE PRECISION DEFAULT 0.0,
                    FOREIGN KEY(order_id) REFERENCES orders(id) ON DELETE CASCADE
                );
            """)
            # 单项目折扣：记录每个项目的原价与折扣金额（旧订单这两栏为空，单据上按「没有折扣」显示）
            cursor.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS original_price DOUBLE PRECISION")
            cursor.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS item_discount DOUBLE PRECISION DEFAULT 0.0")
            cursor.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS price_adjusted BOOLEAN DEFAULT FALSE")
            cursor.execute("ALTER TABLE order_items ADD COLUMN IF NOT EXISTS item_note TEXT DEFAULT ''")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS appointments (
                    id SERIAL PRIMARY KEY,
                    customer_id INTEGER NOT NULL,
                    service_id INTEGER NOT NULL,
                    stylist TEXT NOT NULL,
                    start_time TEXT NOT NULL,
                    end_time TEXT NOT NULL,
                    status TEXT DEFAULT 'CONFIRMED',
                    FOREIGN KEY(customer_id) REFERENCES customers(id),
                    FOREIGN KEY(service_id) REFERENCES services(id)
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS holidays (
                    id SERIAL PRIMARY KEY,
                    date_str TEXT UNIQUE NOT NULL,
                    reason TEXT
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS order_item_staff (
                    id SERIAL PRIMARY KEY,
                    order_item_id INTEGER NOT NULL,
                    staff_name TEXT NOT NULL,
                    commission_amount DOUBLE PRECISION DEFAULT 0.0,
                    FOREIGN KEY(order_item_id) REFERENCES order_items(id) ON DELETE CASCADE
                );
            """)
            # 会员赠送 Credit 的记录表（方便以后对账）
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS credit_logs (
                    id SERIAL PRIMARY KEY,
                    customer_id INTEGER NOT NULL,
                    amount DOUBLE PRECISION NOT NULL,
                    reason TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(customer_id) REFERENCES customers(id)
                );
            """)
            
            # 推荐奖励 + 有效期 Credit
            cursor.execute("ALTER TABLE customers ADD COLUMN IF NOT EXISTS referral_code TEXT")
            cursor.execute("ALTER TABLE customers ADD COLUMN IF NOT EXISTS ref_cycle_start TEXT")
            cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_referral_code ON customers(referral_code) WHERE referral_code IS NOT NULL")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS credit_lots (
                    id SERIAL PRIMARY KEY,
                    customer_id INTEGER NOT NULL,
                    amount DOUBLE PRECISION NOT NULL,
                    remaining DOUBLE PRECISION NOT NULL,
                    kind TEXT NOT NULL,
                    reason TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    order_id INTEGER,
                    referral_id INTEGER,
                    followup_done BOOLEAN DEFAULT FALSE,
                    expired BOOLEAN DEFAULT FALSE,
                    FOREIGN KEY(customer_id) REFERENCES customers(id)
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS credit_lot_usage (
                    id SERIAL PRIMARY KEY,
                    order_id INTEGER NOT NULL,
                    lot_id INTEGER NOT NULL,
                    amount DOUBLE PRECISION NOT NULL
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS referrals (
                    id SERIAL PRIMARY KEY,
                    referrer_id INTEGER NOT NULL,
                    referred_id INTEGER NOT NULL UNIQUE,
                    status TEXT DEFAULT 'PENDING',
                    created_at TEXT NOT NULL,
                    rewarded_at TEXT,
                    cycle_start TEXT,
                    first_order_id INTEGER,
                    reward_lot_id INTEGER,
                    note TEXT DEFAULT '',
                    FOREIGN KEY(referrer_id) REFERENCES customers(id),
                    FOREIGN KEY(referred_id) REFERENCES customers(id)
                );
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS referral_rewards (
                    id SERIAL PRIMARY KEY,
                    referrer_id INTEGER NOT NULL,
                    cycle_start TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    amount DOUBLE PRECISION NOT NULL,
                    lot_id INTEGER,
                    created_at TEXT NOT NULL
                );
            """)

            cursor.execute("INSERT INTO settings (key, value) VALUES ('open_time', '10:00') ON CONFLICT (key) DO NOTHING")
            cursor.execute("INSERT INTO settings (key, value) VALUES ('close_time', '20:00') ON CONFLICT (key) DO NOTHING")
            cursor.execute("INSERT INTO settings (key, value) VALUES ('closed_weekdays', '1') ON CONFLICT (key) DO NOTHING")
            
            cursor.execute("SELECT COUNT(*) FROM services")
            if cursor.fetchone()["count"] == 0:
                sample_services = [
                    ("高级总监剪发", "Services", "剪发", 120.0, 45, 0.0),
                    ("植物精油染发", "Services", "染发", 380.0, 90, 0.0),
                    ("充值 1000 送 200", "Packages", "储值套餐", 1000.0, 0, 1200.0),
                ]
                for s in sample_services:
                    cursor.execute("""
                        INSERT INTO services (name, category_type, sub_category, price, duration, credit_value)
                        VALUES (%s, %s, %s, %s, %s, %s)
                    """, s)

            cursor.execute("SELECT COUNT(*) FROM stylists")
            if cursor.fetchone()["count"] == 0:
                sample_stylists = [
                    ("Alex", "总监"),
                    ("David", "资深设计师"),
                    ("Emma", "高级造型师")
                ]
                for st in sample_stylists:
                    cursor.execute("INSERT INTO stylists (name, title) VALUES (%s, %s)", st)

            cursor.execute("SELECT COUNT(*) FROM staff_ranks")
            if cursor.fetchone()["count"] == 0:
                default_ranks = [
                    ("总监", "percent", 30.0),
                    ("资深设计师", "percent", 20.0),
                    ("初级/助理", "percent", 10.0),
                ]
                for r in default_ranks:
                    cursor.execute("INSERT INTO staff_ranks (name, commission_type, commission_value) VALUES (%s, %s, %s)", r)

            # 首次升级时，把现有服务里已经用过的分类标签迁移进正式的分类表
            cursor.execute("SELECT COUNT(*) FROM service_categories")
            if cursor.fetchone()["count"] == 0:
                cursor.execute("""
                    SELECT DISTINCT sub_category FROM services
                    WHERE sub_category IS NOT NULL AND sub_category NOT IN ('Services', 'Packages', 'Products')
                """)
                for row in cursor.fetchall():
                    cursor.execute("INSERT INTO service_categories (name) VALUES (%s) ON CONFLICT (name) DO NOTHING", (row["sub_category"],))

            cursor.execute("""
                INSERT INTO settings (key, value) VALUES ('schema_version', %s)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, (SCHEMA_VERSION,))
        conn.commit()

with app.app_context():
    init_db()

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("is_admin"):
            return redirect(url_for("admin_login"))
        return f(*args, **kwargs)
    return decorated

def get_setting(key, default):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT value FROM settings WHERE key = %s", (key,))
            row = cursor.fetchone()
            return row["value"] if row else default

def get_int_setting(key, default, minimum=None):
    """安全读取数字类设置：值损坏/非数字时回退默认值，minimum 可防止 0 或负数造成死循环等问题"""
    raw = get_setting(key, str(default))
    try:
        value = int(raw)
    except (ValueError, TypeError):
        value = default
    if minimum is not None:
        value = max(minimum, value)
    return value

def format_duration(minutes):
    """把分钟数转成更友好的显示，如 45min / 1h / 1h 30m，参考 Tunai Pro 的展示方式"""
    if not minutes:
        return ""
    minutes = int(minutes)
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{h}h {m}m"
    if h:
        return f"{h}h"
    return f"{m}min"

def sync_service_categories(cursor):
    """把散落在各个服务 sub_category 字段里、但还没登记进分类管理表的分类名，自动补登记进去。
    保证「分类管理」里看到的清单，永远等于系统里实际在用的所有分类，不会有遗漏或不一致。"""
    cursor.execute("""
        INSERT INTO service_categories (name)
        SELECT DISTINCT sub_category FROM services
        WHERE sub_category IS NOT NULL AND TRIM(sub_category) != ''
          AND sub_category NOT IN ('Services', 'Packages', 'Products')
        ON CONFLICT (name) DO NOTHING
    """)

def find_conflicting_appointment(cursor, stylist, start_str, end_str, exclude_id=None, buffer_minutes=0):
    """检查某发型师在这个时间段是否已经有其他预约（含缓冲时间，缓冲时间内也视为冲突）"""
    if buffer_minutes:
        start_dt = datetime.strptime(start_str, "%Y-%m-%d %H:%M") - timedelta(minutes=buffer_minutes)
        end_dt = datetime.strptime(end_str, "%Y-%m-%d %H:%M") + timedelta(minutes=buffer_minutes)
        start_str = start_dt.strftime("%Y-%m-%d %H:%M")
        end_str = end_dt.strftime("%Y-%m-%d %H:%M")
    query = """
        SELECT id FROM appointments
        WHERE stylist = %s AND status = 'CONFIRMED'
          AND start_time < %s AND end_time > %s
    """
    params = [stylist, end_str, start_str]
    if exclude_id:
        query += " AND id != %s"
        params.append(exclude_id)
    cursor.execute(query, params)
    return cursor.fetchone()

LAYOUT_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Dew Hair Salon 管理系统</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
    <script src="https://cdn.tailwindcss.com"></script>
    <style>body { font-family: 'Inter', sans-serif; }</style>
</head>
<body class="bg-gray-100 min-h-screen">
    <nav class="bg-indigo-600 text-white p-4 shadow-md">
        <div class="container mx-auto flex justify-between items-center">
            <h1 class="text-xl font-bold">Dew Hair Salon 管理后台</h1>
            <div class="flex space-x-2 text-sm font-bold">
                <a href="/admin/pos" class="hover:bg-indigo-700 px-2 py-1 rounded">POS 收银</a>
                <a href="/admin/appointments" class="hover:bg-indigo-700 px-2 py-1 rounded">预约管理</a>
                <a href="/admin/customers" class="hover:bg-indigo-700 px-2 py-1 rounded">会员与历史记录</a>
                <a href="/admin/orders" class="hover:bg-indigo-700 px-2 py-1 rounded">订单历史</a>
                <a href="/admin" class="hover:bg-indigo-700 px-2 py-1 rounded">营业、项目与员工</a>
                <a href="/admin/staff" class="hover:bg-indigo-700 px-2 py-1 rounded">员工与佣金管理</a>
                <a href="/admin/reports" class="hover:bg-indigo-700 px-2 py-1 rounded">90天报表</a>
                <a href="/admin/payroll" class="hover:bg-indigo-700 px-2 py-1 rounded">薪资报表</a>
                <a href="/admin/referrals" class="hover:bg-indigo-700 px-2 py-1 rounded">🎁 推荐与Credit</a>
                <a href="/admin/settings" class="hover:bg-indigo-700 px-2 py-1 rounded">⚙️ 设置</a>
                <a href="/" target="_blank" class="bg-green-600 px-2 py-1 rounded hover:bg-green-700">🔗 顾客预约页面</a>
                <a href="/admin/logout" class="bg-red-500 px-2 py-1 rounded hover:bg-red-600">退出</a>
            </div>
        </div>
    </nav>
    <main class="container mx-auto p-6">
        {% block content %}{% endblock %}
    </main>
</body>
</html>
"""

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    error = None
    if request.method == "POST":
        password = request.form.get("password", "")
        if hmac.compare_digest(password, ADMIN_PASSWORD):
            session["is_admin"] = True
            return redirect(url_for("admin_dashboard"))
        error = "密码错误，默认密码为：123456"
    return render_template_string("""
        <div style="max-width:400px;margin:100px auto;padding:20px;border:1px solid #ccc;text-align:center;font-family:sans-serif;border-radius:8px;background:white;">
            <h2>Dew Hair Salon 管理后台</h2>
            {% if error %}<p style="color:red;">{{ error }}</p>{% endif %}
            <form method="POST">
                <input type="password" name="password" placeholder="密码 (默认: 123456)" style="width:100%;padding:10px;margin:10px 0;box-sizing:border-box;" required>
                <button style="width:100%;padding:10px;background:#4f46e5;color:white;border:none;border-radius:4px;font-weight:bold;cursor:pointer;">登录系统</button>
            </form>
        </div>
    """, error=error)

@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)
    return redirect(url_for("admin_login"))

@app.route("/admin")
@admin_required
def admin_dashboard():
    sweep_and_commit()
    expiring_count = count_expiring_customers()
    open_time = get_setting("open_time", "10:00")
    close_time = get_setting("close_time", "20:00")
    closed_wd = get_setting("closed_weekdays", "1")
    slot_interval = get_setting("slot_interval_minutes", "30")
    max_advance_days = get_setting("max_advance_days", "30")
    buffer_minutes = get_setting("buffer_minutes", "0")
    
    current_month_prefix = datetime.now(MY_TZ).strftime("%Y-%m")
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM services ORDER BY category_type, sub_category")
            services = cursor.fetchall()
            sync_service_categories(cursor)
            conn.commit()
            cursor.execute("SELECT name FROM service_categories ORDER BY name")
            existing_categories = [r["name"] for r in cursor.fetchall()]
            cursor.execute("SELECT * FROM stylists ORDER BY id DESC")
            stylists = cursor.fetchall()
            cursor.execute("SELECT * FROM holidays ORDER BY date_str DESC")
            holidays = cursor.fetchall()
            
            cursor.execute("""
                SELECT staff_name, SUM(item_count) as item_count, SUM(total_sales) as total_sales, SUM(total_commission) as total_commission
                FROM (
                    -- 新版协作结账记录（更新后产生的订单）
                    SELECT os.staff_name as staff_name,
                           COUNT(os.id) as item_count,
                           SUM(i.price) as total_sales,
                           SUM(os.commission_amount) as total_commission
                    FROM order_item_staff os
                    JOIN order_items i ON os.order_item_id = i.id
                    JOIN orders o ON i.order_id = o.id
                    WHERE o.status = 'NORMAL' AND o.created_at LIKE %s
                    GROUP BY os.staff_name

                    UNION ALL

                    -- 旧版单员工记录（更新前产生的订单，没有协作明细表数据）
                    SELECT i.staff_name as staff_name,
                           COUNT(i.id) as item_count,
                           SUM(i.price) as total_sales,
                           SUM(i.commission) as total_commission
                    FROM order_items i
                    JOIN orders o ON i.order_id = o.id
                    WHERE o.status = 'NORMAL' AND o.created_at LIKE %s
                      AND i.staff_name IS NOT NULL AND i.staff_name != ''
                      AND NOT EXISTS (SELECT 1 FROM order_item_staff os2 WHERE os2.order_item_id = i.id)
                    GROUP BY i.staff_name
                ) combined
                GROUP BY staff_name
                ORDER BY total_commission DESC
            """, (f"{current_month_prefix}%", f"{current_month_prefix}%"))
            staff_performance = cursor.fetchall()
        
    return render_template_string(LAYOUT_TEMPLATE.replace("{% block content %}{% endblock %}", """
        {% if expiring_count %}
        <a href="/admin/referrals#expiring" class="block mb-4 p-4 bg-amber-50 border border-amber-200 rounded-xl text-amber-800 font-bold text-sm hover:bg-amber-100">⏰ 有 {{ expiring_count }} 位顾客的 Credit 即将到期，点这里去跟进 →</a>
        {% endif %}
        <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
            <div class="md:col-span-2 space-y-6">
                <!-- 当月员工佣金与业绩统计 -->
                <div class="bg-white p-6 rounded shadow">
                    <h2 class="text-xl font-bold mb-4 text-indigo-600">🏆 本月 ({{ current_month }}) 员工销售业绩与佣金看板</h2>
                    <table class="w-full text-left">
                        <thead>
                            <tr class="border-b bg-gray-50 text-sm">
                                <th class="p-2">员工姓名</th>
                                <th class="p-2">服务项目数</th>
                                <th class="p-2">总销售额 (RM)</th>
                                <th class="p-2 text-green-700">应发佣金 (RM)</th>
                            </tr>
                        </thead>
                        <tbody>
                            {% for sp in staff_performance %}
                            <tr class="border-b">
                                <td class="p-2 font-bold">{{ sp.staff_name }}</td>
                                <td class="p-2">{{ sp.item_count }}</td>
                                <td class="p-2 font-bold">RM {{ "%.2f"|format(sp.total_sales) }}</td>
                                <td class="p-2 font-bold text-green-600">RM {{ "%.2f"|format(sp.total_commission) }}</td>
                            </tr>
                            {% else %}
                            <tr><td colspan="4" class="p-3 text-gray-400">本月暂无员工佣金结算记录</td></tr>
                            {% endfor %}
                        </tbody>
                    </table>
                </div>

                <!-- 营业与休息日设置：已移到统一设置页 -->
                <div class="bg-white p-6 rounded shadow flex items-center justify-between">
                    <div>
                        <h2 class="text-xl font-bold">营业时间、预约规则、分类与通知</h2>
                        <p class="text-sm text-gray-500 mt-1">开门时间、休息日、预约间隔、服务分类、新预约通知等都整合到了统一的设置页面</p>
                    </div>
                    <a href="/admin/settings" class="bg-indigo-600 text-white px-4 py-2.5 rounded-lg text-sm font-bold hover:bg-indigo-700 flex-shrink-0">⚙️ 前往设置</a>
                </div>

                <!-- 员工团队管理 -->
                <div class="bg-white p-6 rounded shadow">
                    <div class="flex justify-between items-center mb-4">
                        <h2 class="text-xl font-bold">发型师 / 员工团队管理</h2>
                        <a href="/admin/staff" class="bg-indigo-600 text-white px-3 py-1.5 rounded text-sm font-bold hover:bg-indigo-700">👥 前往员工与佣金管理 →</a>
                    </div>
                    <table class="w-full text-left">
                        <thead><tr class="border-b"><th class="p-2">姓名</th><th class="p-2">职级/头衔</th><th class="p-2">操作</th></tr></thead>
                        <tbody>
                            {% for st in stylists %}
                            <tr class="border-b">
                                <td class="p-2 font-bold text-indigo-600">{{ st.name }}</td>
                                <td class="p-2">{{ st.title }}</td>
                                <td class="p-2">
                                    <a href="/admin/stylist/delete/{{ st.id }}" onclick="return confirm('确定要删除该发型师吗？')" class="text-red-500 text-sm font-bold">删除</a>
                                </td>
                            </tr>
                            {% else %}
                            <tr><td colspan="3" class="p-2 text-gray-400">暂无员工</td></tr>
                            {% endfor %}
                        </tbody>
                    </table>
                </div>

                <!-- 项目与套餐列表 -->
                <div class="bg-white p-6 rounded shadow">
                    <h2 class="text-xl font-bold mb-1">项目与充值套餐管理</h2>
                    <p class="text-xs text-gray-500 mb-4">直接在下面表格里改名字、价格、分类、时长，改完点"保存"就行，不需要删除重加。</p>
                    <table class="w-full text-left">
                        <thead><tr class="border-b text-xs text-gray-500"><th class="p-2">类型</th><th class="p-2">分类标签</th><th class="p-2">名称</th><th class="p-2">售价 (RM)</th><th class="p-2">时长(分)</th><th class="p-2">Credit</th><th class="p-2">库存</th><th class="p-2">线上预约</th><th class="p-2">操作</th></tr></thead>
                        <tbody>
                            {% for item in services %}
                            <tr class="border-b {% if item.is_active == false %}bg-gray-100 opacity-60{% elif item.category_type == 'Products' and item.stock_qty is not none and item.stock_qty <= 5 %}bg-orange-50{% endif %}">
                                <form action="/admin/service/update/{{ item.id }}" method="POST" class="contents">
                                <td class="p-2">
                                    <select name="category_type" class="border rounded p-1 text-xs">
                                        <option value="Services" {% if item.category_type == 'Services' %}selected{% endif %}>Services</option>
                                        <option value="Packages" {% if item.category_type == 'Packages' %}selected{% endif %}>Packages</option>
                                        <option value="Products" {% if item.category_type == 'Products' %}selected{% endif %}>Products</option>
                                    </select>
                                </td>
                                <td class="p-2">
                                    <select name="sub_category" class="border rounded p-1 text-xs w-24">
                                        {% for c in existing_categories %}
                                        <option value="{{ c }}" {% if item.sub_category == c %}selected{% endif %}>{{ c }}</option>
                                        {% endfor %}
                                        {% if item.sub_category and item.sub_category not in existing_categories %}
                                        <option value="{{ item.sub_category }}" selected>{{ item.sub_category }} (未登记)</option>
                                        {% endif %}
                                    </select>
                                </td>
                                <td class="p-2"><input type="text" name="name" value="{{ item.name }}" class="border rounded p-1 text-sm w-28" required></td>
                                <td class="p-2"><input type="number" step="0.01" name="price" value="{{ item.price }}" class="border rounded p-1 text-sm w-20 font-bold text-red-600" required></td>
                                <td class="p-2"><input type="number" name="duration" value="{{ item.duration }}" class="border rounded p-1 text-sm w-16"></td>
                                <td class="p-2"><input type="number" step="0.01" name="credit_value" value="{{ item.credit_value }}" class="border rounded p-1 text-sm w-20" placeholder="仅Packages"></td>
                                <td class="p-2">
                                    {% if item.category_type == 'Products' %}
                                        <span class="font-bold {% if item.stock_qty is none or item.stock_qty <= 5 %}text-orange-600{% else %}text-gray-700{% endif %}">{{ item.stock_qty if item.stock_qty is not none else 0 }}</span>
                                    {% else %}-{% endif %}
                                </td>
                                <td class="p-2 text-center">
                                    <input type="checkbox" name="bookable_online" {% if item.bookable_online %}checked{% endif %} class="w-4 h-4">
                                </td>
                                <td class="p-2 flex gap-2 items-center flex-wrap">
                                    <button class="bg-indigo-600 text-white px-2.5 py-1 rounded text-xs font-bold hover:bg-indigo-700">保存</button>
                                </form>
                                    {% if item.category_type == 'Products' %}
                                    <form action="/admin/service/restock/{{ item.id }}" method="POST" class="inline-flex gap-1">
                                        <input type="number" name="delta" placeholder="+数量" class="border rounded p-1 w-14 text-xs" required>
                                        <button class="bg-green-600 text-white px-2 py-1 rounded text-[10px] font-bold hover:bg-green-700">补货</button>
                                    </form>
                                    {% endif %}
                                    {% if item.is_active == false %}
                                        <a href="/admin/service/reactivate/{{ item.id }}" class="text-green-600 text-xs font-bold">重新上架</a>
                                    {% else %}
                                        <a href="/admin/service/delete/{{ item.id }}" onclick="return confirm('确定要删除吗？如果已有历史订单/预约用过这个项目，会自动改成下架而不是真删。')" class="text-red-500 text-xs font-bold">删除/下架</a>
                                    {% endif %}
                                </td>
                            </tr>
                            {% endfor %}
                        </tbody>
                    </table>
                </div>
            </div>

            <!-- 右侧：添加表单 -->
            <div class="space-y-6">
                <div class="bg-white p-6 rounded shadow">
                    <h2 class="text-xl font-bold mb-4">添加发型师</h2>
                    <form action="/admin/stylist/add" method="POST">
                        <div class="mb-3">
                            <label class="block text-sm font-medium">姓名</label>
                            <input type="text" name="name" class="w-full border rounded p-2" required placeholder="如: Kevin">
                        </div>
                        <div class="mb-3">
                            <label class="block text-sm font-medium">职级 / 简介</label>
                            <input type="text" name="title" class="w-full border rounded p-2" required placeholder="如: 高级造型师">
                        </div>
                        <button class="w-full bg-indigo-600 text-white font-bold py-2 rounded hover:bg-indigo-700">确认添加员工</button>
                    </form>
                </div>

                <div class="bg-white p-6 rounded shadow">
                    <h2 class="text-xl font-bold mb-4">添加服务或套餐</h2>
                    <form action="/admin/service/add" method="POST">
                        <div class="mb-3">
                            <label class="block text-sm font-medium">名称</label>
                            <input type="text" name="name" class="w-full border rounded p-2" required>
                        </div>
                        <div class="mb-3">
                            <label class="block text-sm font-medium">分类类型</label>
                            <select name="category_type" id="cat_type_select" onchange="toggleCreditInput(this)" class="w-full border rounded p-2">
                                <option value="Services">Services (服务项目)</option>
                                <option value="Packages">Packages (储值套餐)</option>
                                <option value="Products">Products (零售产品)</option>
                            </select>
                        </div>
                        <div class="mb-3">
                            <label class="block text-sm font-medium">服务分类标签 (用于 POS 分类)</label>
                            <select name="sub_category" id="sub_category_select" onchange="toggleNewCategoryInput(this)" class="w-full border rounded p-2">
                                {% if not existing_categories %}
                                <option value="">-- 还没有分类，先在下面新增一个 --</option>
                                {% endif %}
                                {% for c in existing_categories %}
                                <option value="{{ c }}">{{ c }}</option>
                                {% endfor %}
                                <option value="__new__">+ 新增分类...</option>
                            </select>
                            <input type="text" name="new_category_name" id="new_category_name" class="w-full border rounded p-2 mt-2" placeholder="输入新分类名称，如: Ala Carte" style="display:{% if not existing_categories %}block{% else %}none{% endif %};">
                        </div>
                        <div class="mb-3">
                            <label class="block text-sm font-medium">售价 / 金额 (RM)</label>
                            <input type="number" step="0.01" name="price" class="w-full border rounded p-2" required>
                        </div>
                        <div class="mb-3" id="credit_value_div" style="display:none;">
                            <label class="block text-sm font-medium text-green-600 font-bold">赠送 Credit (RM)</label>
                            <input type="number" step="0.01" name="credit_value" class="w-full border rounded p-2" placeholder="例如: 1200">
                        </div>
                        <div class="mb-3" id="stock_qty_div" style="display:none;">
                            <label class="block text-sm font-medium text-orange-600 font-bold">初始库存数量</label>
                            <input type="number" name="stock_qty" class="w-full border rounded p-2" placeholder="例如: 20">
                        </div>
                        <div class="mb-4">
                            <label class="block text-sm font-medium">耗时 (分钟，零售产品可填0)</label>
                            <input type="number" name="duration" class="w-full border rounded p-2" value="30" required>
                        </div>
                        <div class="mb-4 flex items-center gap-2">
                            <input type="checkbox" name="bookable_online" id="bookable_online_chk" checked class="w-4 h-4">
                            <label for="bookable_online_chk" class="text-sm font-medium">开放顾客线上预约（取消勾选则只能后台 POS 销售，不会出现在顾客预约页面）</label>
                        </div>
                        <button class="w-full bg-indigo-600 text-white font-bold py-2 rounded hover:bg-indigo-700">确认添加服务</button>
                    </form>
                </div>
            </div>
        </div>
        <script>
            function toggleCreditInput(sel) {
                document.getElementById('credit_value_div').style.display = (sel.value === 'Packages') ? 'block' : 'none';
                document.getElementById('stock_qty_div').style.display = (sel.value === 'Products') ? 'block' : 'none';
            }
            function toggleNewCategoryInput(sel) {
                document.getElementById('new_category_name').style.display = (sel.value === '__new__' || sel.value === '') ? 'block' : 'none';
            }
        </script>
    """), services=services, stylists=stylists, holidays=holidays, open_time=open_time, close_time=close_time, closed_wd=closed_wd, current_month=current_month_prefix, staff_performance=staff_performance, existing_categories=existing_categories, slot_interval=slot_interval, max_advance_days=max_advance_days, buffer_minutes=buffer_minutes, expiring_count=expiring_count)

@app.route("/admin/stylist/add", methods=["POST"])
@admin_required
def add_stylist():
    name = request.form.get("name")
    title = request.form.get("title")
    rank_name = request.form.get("rank_name", "")
    commission_type = request.form.get("commission_type", "percent")
    commission_value = float(request.form.get("commission_value", 0) or 0)
    with get_db() as conn:
        with conn.cursor() as cursor:
            try:
                cursor.execute("""
                    INSERT INTO stylists (name, title, rank_name, commission_type, commission_value)
                    VALUES (%s, %s, %s, %s, %s)
                """, (name, title, rank_name, commission_type, commission_value))
                conn.commit()
            except:
                conn.rollback()
    # 从员工管理页添加的，添加完返回员工管理页；否则返回原来的总览页
    if request.referrer and "/admin/staff" in request.referrer:
        return redirect(url_for("admin_staff"))
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/stylist/delete/<int:id>")
@admin_required
def delete_stylist(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM stylists WHERE id = %s", (id,))
            conn.commit()
    return redirect(url_for("admin_dashboard"))

STAFF_MANAGEMENT_TEMPLATE = """
    <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
        <div class="md:col-span-2 space-y-6">
            <!-- 职级预设：总监/资深/初级等不同比例 -->
            <div class="bg-white p-6 rounded shadow">
                <h2 class="text-xl font-bold mb-1 text-indigo-600">🎖️ 职级提成预设</h2>
                <p class="text-xs text-gray-500 mb-4">设定好每个职级的默认提成比例，添加/编辑员工时选职级即可一键带入，仍可单独为某个员工微调。</p>
                <table class="w-full text-left border-collapse mb-4">
                    <thead><tr class="border-b bg-gray-50 text-sm"><th class="p-2">职级名称</th><th class="p-2">提成方式</th><th class="p-2">提成数值</th><th class="p-2">操作</th></tr></thead>
                    <tbody>
                        {% for r in ranks %}
                        <tr class="border-b">
                            <form action="/admin/ranks/update/{{ r.id }}" method="POST" class="contents">
                            <td class="p-2"><input type="text" name="name" value="{{ r.name }}" class="border rounded p-1.5 w-full font-bold" required></td>
                            <td class="p-2">
                                <select name="commission_type" class="border rounded p-1.5">
                                    <option value="percent" {% if r.commission_type == 'percent' %}selected{% endif %}>按百分比 (%)</option>
                                    <option value="fixed" {% if r.commission_type == 'fixed' %}selected{% endif %}>固定金额 (RM)</option>
                                </select>
                            </td>
                            <td class="p-2"><input type="number" step="0.01" name="commission_value" value="{{ r.commission_value }}" class="border rounded p-1.5 w-24"></td>
                            <td class="p-2 flex gap-2 items-center">
                                <button class="bg-indigo-600 text-white px-3 py-1 rounded text-xs font-bold hover:bg-indigo-700">保存</button>
                            </form>
                                <a href="/admin/ranks/delete/{{ r.id }}" onclick="return confirm('确定删除该职级吗？已使用该职级的员工不会被删除，只是失去预设标签。')" class="text-red-500 text-xs font-bold">删除</a>
                            </td>
                        </tr>
                        {% else %}
                        <tr><td colspan="4" class="p-3 text-gray-400">暂无职级预设</td></tr>
                        {% endfor %}
                    </tbody>
                </table>
                <form action="/admin/ranks/add" method="POST" class="flex gap-2 items-end">
                    <div class="flex-grow">
                        <label class="block text-xs font-medium text-gray-600">新职级名称</label>
                        <input type="text" name="name" class="border rounded p-2 w-full text-sm" required placeholder="如: 总监">
                    </div>
                    <select name="commission_type" class="border rounded p-2 text-sm">
                        <option value="percent">按百分比 (%)</option>
                        <option value="fixed">固定金额 (RM)</option>
                    </select>
                    <input type="number" step="0.01" name="commission_value" class="border rounded p-2 text-sm w-24" value="0" placeholder="数值">
                    <button class="bg-indigo-600 text-white px-4 py-2 rounded text-sm font-bold hover:bg-indigo-700">添加职级</button>
                </form>
            </div>

            <div class="bg-white p-6 rounded shadow">
                <h2 class="text-xl font-bold mb-4 text-indigo-600">👥 员工列表</h2>
                <table class="w-full text-left border-collapse">
                    <thead>
                        <tr class="border-b bg-gray-50 text-sm">
                            <th class="p-2">姓名</th>
                            <th class="p-2">职级/头衔</th>
                            <th class="p-2">所属职级预设</th>
                            <th class="p-2">提成方式</th>
                            <th class="p-2">提成数值</th>
                            <th class="p-2">操作</th>
                        </tr>
                    </thead>
                    <tbody>
                        {% for st in stylists %}
                        <tr class="border-b" id="row-{{ st.id }}">
                            <form action="/admin/staff/update/{{ st.id }}" method="POST" class="contents" onsubmit="return true;">
                            <td class="p-2">
                                <input type="text" name="name" value="{{ st.name }}" class="border rounded p-1.5 w-full font-bold text-indigo-600" required>
                            </td>
                            <td class="p-2">
                                <input type="text" name="title" value="{{ st.title }}" class="border rounded p-1.5 w-full" required>
                            </td>
                            <td class="p-2">
                                <select name="rank_name" class="border rounded p-1.5" onchange="applyRankPreset(this)">
                                    <option value="">-- 不挂职级 --</option>
                                    {% for r in ranks %}
                                    <option value="{{ r.name }}" data-type="{{ r.commission_type }}" data-value="{{ r.commission_value }}" {% if st.rank_name == r.name %}selected{% endif %}>{{ r.name }}</option>
                                    {% endfor %}
                                </select>
                            </td>
                            <td class="p-2">
                                <select name="commission_type" class="border rounded p-1.5 commission-type-select">
                                    <option value="percent" {% if st.commission_type == 'percent' %}selected{% endif %}>按百分比 (%)</option>
                                    <option value="fixed" {% if st.commission_type == 'fixed' %}selected{% endif %}>固定金额 (RM)</option>
                                </select>
                            </td>
                            <td class="p-2">
                                <input type="number" step="0.01" name="commission_value" value="{{ st.commission_value }}" class="border rounded p-1.5 w-24 commission-value-input">
                            </td>
                            <td class="p-2 flex gap-2 items-center">
                                <button class="bg-indigo-600 text-white px-3 py-1 rounded text-xs font-bold hover:bg-indigo-700">保存</button>
                            </form>
                                <a href="/admin/stylist/delete/{{ st.id }}" onclick="return confirm('确定要删除该员工吗？')" class="text-red-500 text-xs font-bold">删除</a>
                            </td>
                        </tr>
                        {% else %}
                        <tr><td colspan="6" class="p-3 text-gray-400">暂无员工，请在右侧添加</td></tr>
                        {% endfor %}
                    </tbody>
                </table>
                <p class="text-xs text-gray-500 mt-3">💡 选好「所属职级预设」会自动带入该职级的提成设置，你也可以在后面两栏手动改成这个员工专属的数值。POS 收银时会按这里最终保存的数值计算建议佣金。</p>
            </div>
        </div>

        <div class="bg-white p-6 rounded shadow h-fit">
            <h2 class="text-xl font-bold mb-4">添加新员工</h2>
            <form action="/admin/stylist/add" method="POST">
                <div class="mb-3">
                    <label class="block text-sm font-medium">姓名</label>
                    <input type="text" name="name" class="w-full border rounded p-2" required placeholder="如: Kevin">
                </div>
                <div class="mb-3">
                    <label class="block text-sm font-medium">职级 / 简介（自由文字）</label>
                    <input type="text" name="title" class="w-full border rounded p-2" required placeholder="如: 高级造型师">
                </div>
                <div class="mb-3">
                    <label class="block text-sm font-medium">所属职级预设（可选，自动带入提成）</label>
                    <select name="rank_name" class="w-full border rounded p-2" onchange="applyRankPresetAdd(this)">
                        <option value="">-- 不挂职级，手动设置 --</option>
                        {% for r in ranks %}
                        <option value="{{ r.name }}" data-type="{{ r.commission_type }}" data-value="{{ r.commission_value }}">{{ r.name }}</option>
                        {% endfor %}
                    </select>
                </div>
                <div class="mb-3">
                    <label class="block text-sm font-medium">提成方式</label>
                    <select name="commission_type" id="add_commission_type" class="w-full border rounded p-2">
                        <option value="percent">按百分比 (%)</option>
                        <option value="fixed">固定金额 (RM)</option>
                    </select>
                </div>
                <div class="mb-4">
                    <label class="block text-sm font-medium">提成数值</label>
                    <input type="number" step="0.01" name="commission_value" id="add_commission_value" class="w-full border rounded p-2" value="0" placeholder="例如: 20 (代表20%) 或 15 (代表RM15)">
                </div>
                <button class="w-full bg-indigo-600 text-white font-bold py-2 rounded hover:bg-indigo-700">确认添加员工</button>
            </form>
        </div>
    </div>
    <script>
        function applyRankPreset(sel) {
            const opt = sel.options[sel.selectedIndex];
            if (!opt.value) return;
            const row = sel.closest('tr');
            row.querySelector('.commission-type-select').value = opt.getAttribute('data-type');
            row.querySelector('.commission-value-input').value = opt.getAttribute('data-value');
        }
        function applyRankPresetAdd(sel) {
            const opt = sel.options[sel.selectedIndex];
            if (!opt.value) return;
            document.getElementById('add_commission_type').value = opt.getAttribute('data-type');
            document.getElementById('add_commission_value').value = opt.getAttribute('data-value');
        }
    </script>
"""

@app.route("/admin/staff")
@admin_required
def admin_staff():
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM stylists ORDER BY id DESC")
            stylists = cursor.fetchall()
            cursor.execute("SELECT * FROM staff_ranks ORDER BY commission_value DESC")
            ranks = cursor.fetchall()
    return render_template_string(LAYOUT_TEMPLATE.replace("{% block content %}{% endblock %}", STAFF_MANAGEMENT_TEMPLATE), stylists=stylists, ranks=ranks)

@app.route("/admin/staff/update/<int:id>", methods=["POST"])
@admin_required
def admin_staff_update(id):
    name = request.form.get("name")
    title = request.form.get("title")
    rank_name = request.form.get("rank_name", "")
    commission_type = request.form.get("commission_type", "percent")
    commission_value = float(request.form.get("commission_value", 0) or 0)
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                UPDATE stylists SET name = %s, title = %s, rank_name = %s, commission_type = %s, commission_value = %s
                WHERE id = %s
            """, (name, title, rank_name, commission_type, commission_value, id))
            conn.commit()
    return redirect(url_for("admin_staff"))

@app.route("/admin/ranks/add", methods=["POST"])
@admin_required
def admin_ranks_add():
    name = request.form.get("name")
    commission_type = request.form.get("commission_type", "percent")
    commission_value = float(request.form.get("commission_value", 0) or 0)
    with get_db() as conn:
        with conn.cursor() as cursor:
            try:
                cursor.execute("""
                    INSERT INTO staff_ranks (name, commission_type, commission_value) VALUES (%s, %s, %s)
                """, (name, commission_type, commission_value))
                conn.commit()
            except:
                conn.rollback()
    return redirect(url_for("admin_staff"))

@app.route("/admin/ranks/update/<int:id>", methods=["POST"])
@admin_required
def admin_ranks_update(id):
    name = request.form.get("name")
    commission_type = request.form.get("commission_type", "percent")
    commission_value = float(request.form.get("commission_value", 0) or 0)
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT name FROM staff_ranks WHERE id = %s", (id,))
            old = cursor.fetchone()
            cursor.execute("""
                UPDATE staff_ranks SET name = %s, commission_type = %s, commission_value = %s WHERE id = %s
            """, (name, commission_type, commission_value, id))
            # 同步更新已经挂了这个职级名字的员工的显示名（提成数值本身不会被联动覆盖，员工需要重新保存才会应用新数值）
            if old and old["name"] != name:
                cursor.execute("UPDATE stylists SET rank_name = %s WHERE rank_name = %s", (name, old["name"]))
            conn.commit()
    return redirect(url_for("admin_staff"))

@app.route("/admin/ranks/delete/<int:id>")
@admin_required
def admin_ranks_delete(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM staff_ranks WHERE id = %s", (id,))
            conn.commit()
    return redirect(url_for("admin_staff"))

@app.route("/admin/settings/update", methods=["POST"])
@admin_required
def update_settings():
    open_time = request.form.get("open_time", "10:00")
    close_time = request.form.get("close_time", "20:00")
    closed_weekdays = request.form.get("closed_weekdays", "1")
    try:
        slot_interval_minutes = str(max(5, int(request.form.get("slot_interval_minutes", "30") or 30)))
    except (ValueError, TypeError):
        slot_interval_minutes = "30"
    max_advance_days = request.form.get("max_advance_days", "30") or "30"
    buffer_minutes = request.form.get("buffer_minutes", "0") or "0"
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("INSERT INTO settings (key, value) VALUES ('open_time', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (open_time,))
            cursor.execute("INSERT INTO settings (key, value) VALUES ('close_time', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (close_time,))
            cursor.execute("INSERT INTO settings (key, value) VALUES ('closed_weekdays', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (closed_weekdays,))
            cursor.execute("INSERT INTO settings (key, value) VALUES ('slot_interval_minutes', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (slot_interval_minutes,))
            cursor.execute("INSERT INTO settings (key, value) VALUES ('max_advance_days', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (max_advance_days,))
            cursor.execute("INSERT INTO settings (key, value) VALUES ('buffer_minutes', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (buffer_minutes,))
            conn.commit()
    return redirect(url_for("admin_settings"))

@app.route("/admin/holiday/add", methods=["POST"])
@admin_required
def add_holiday():
    date_str = request.form.get("date_str")
    reason = request.form.get("reason", "闭店休息")
    with get_db() as conn:
        with conn.cursor() as cursor:
            try:
                cursor.execute("INSERT INTO holidays (date_str, reason) VALUES (%s, %s)", (date_str, reason))
                conn.commit()
            except:
                conn.rollback()
    return redirect(url_for("admin_settings"))

@app.route("/admin/holiday/delete/<int:id>")
@admin_required
def delete_holiday(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM holidays WHERE id = %s", (id,))
            conn.commit()
    return redirect(url_for("admin_settings"))

@app.route("/admin/categories/add", methods=["POST"])
@admin_required
def admin_categories_add():
    name = (request.form.get("name") or "").strip()
    with get_db() as conn:
        with conn.cursor() as cursor:
            if name:
                try:
                    cursor.execute("INSERT INTO service_categories (name) VALUES (%s)", (name,))
                    conn.commit()
                except:
                    conn.rollback()
    return redirect(url_for("admin_settings"))

@app.route("/admin/categories/update/<int:id>", methods=["POST"])
@admin_required
def admin_categories_update(id):
    new_name = (request.form.get("name") or "").strip()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT name FROM service_categories WHERE id = %s", (id,))
            old = cursor.fetchone()
            if old and new_name:
                cursor.execute("UPDATE service_categories SET name = %s WHERE id = %s", (new_name, id))
                # 同步更新所有用到这个旧分类名的服务
                cursor.execute("UPDATE services SET sub_category = %s WHERE sub_category = %s", (new_name, old["name"]))
                conn.commit()
    return redirect(url_for("admin_settings"))

@app.route("/admin/categories/delete/<int:id>")
@admin_required
def admin_categories_delete(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM service_categories WHERE id = %s", (id,))
            conn.commit()
    return redirect(url_for("admin_settings"))

def send_telegram_notification(message):
    """通过 Telegram Bot 发送新预约通知，没配置 token/chat_id 时静默跳过"""
    bot_token = get_setting("telegram_bot_token", "")
    chat_id = get_setting("telegram_chat_id", "")
    if not bot_token or not chat_id:
        return False
    try:
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": message}).encode()
        req = urllib.request.Request(url, data=data)
        urllib.request.urlopen(req, timeout=5)
        return True
    except Exception:
        return False

def send_email_notification(subject, message):
    """通过 Gmail SMTP 发送新预约通知邮件，没配置邮箱信息时静默跳过"""
    gmail_address = get_setting("notify_gmail_address", "")
    gmail_app_password = get_setting("notify_gmail_app_password", "")
    to_email = get_setting("notify_to_email", "") or gmail_address
    if not gmail_address or not gmail_app_password or not to_email:
        return False
    try:
        import smtplib
        from email.mime.text import MIMEText
        msg = MIMEText(message, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = gmail_address
        msg["To"] = to_email
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=8) as server:
            server.login(gmail_address, gmail_app_password)
            server.sendmail(gmail_address, [to_email], msg.as_string())
        return True
    except Exception:
        return False

def notify_new_booking(message):
    """新预约通知：Telegram 和邮件哪个配置了就发哪个，两个都配置了就都发"""
    sent_telegram = send_telegram_notification(message)
    sent_email = send_email_notification("🔔 Dew Hair Salon - New Booking", message)
    return sent_telegram or sent_email

@app.route("/admin/notifications/update", methods=["POST"])
@admin_required
def admin_notifications_update():
    bot_token = request.form.get("telegram_bot_token", "").strip()
    chat_id = request.form.get("telegram_chat_id", "").strip()
    gmail_address = request.form.get("notify_gmail_address", "").strip()
    gmail_app_password = request.form.get("notify_gmail_app_password", "").strip()
    to_email = request.form.get("notify_to_email", "").strip()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("INSERT INTO settings (key, value) VALUES ('telegram_bot_token', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (bot_token,))
            cursor.execute("INSERT INTO settings (key, value) VALUES ('telegram_chat_id', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (chat_id,))
            cursor.execute("INSERT INTO settings (key, value) VALUES ('notify_gmail_address', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (gmail_address,))
            cursor.execute("INSERT INTO settings (key, value) VALUES ('notify_gmail_app_password', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (gmail_app_password,))
            cursor.execute("INSERT INTO settings (key, value) VALUES ('notify_to_email', %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value", (to_email,))
            conn.commit()
    return redirect(url_for("admin_settings"))

@app.route("/admin/notifications/test")
@admin_required
def admin_notifications_test():
    ok = notify_new_booking("🔔 Dew Hair Salon: 这是一条测试通知，如果你收到这条消息，说明通知设置成功了！")
    return redirect(url_for("admin_settings", test_result="ok" if ok else "fail"))

@app.route("/admin/set-lang/<lang>")
@admin_required
def admin_set_lang(lang):
    next_url = request.args.get("next") or url_for("admin_dashboard")
    resp = redirect(next_url)
    resp.set_cookie("admin_lang", "en" if lang == "en" else "zh", max_age=60*60*24*365)
    return resp

SETTINGS_TEMPLATE = """
    <div class="space-y-6">
        {% if test_result == 'ok' %}
        <div class="p-3 bg-green-50 border border-green-200 text-green-700 rounded-lg text-sm font-bold">✅ 测试通知已发送，请检查你的 Telegram</div>
        {% elif test_result == 'fail' %}
        <div class="p-3 bg-red-50 border border-red-200 text-red-700 rounded-lg text-sm font-bold">⚠️ 发送失败，请检查 Bot Token 和 Chat ID 是否正确</div>
        {% endif %}

        <!-- 营业时间与预约规则 -->
        <div class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
            <h2 class="text-lg font-bold text-gray-900 mb-4">🕐 营业时间与预约规则</h2>
            <form action="/admin/settings/update" method="POST" class="grid grid-cols-2 md:grid-cols-4 gap-4 items-end">
                <div>
                    <label class="block text-xs font-semibold text-gray-500 mb-1">开门时间</label>
                    <input type="time" name="open_time" value="{{ open_time }}" class="w-full border border-gray-200 rounded-lg p-2 text-sm" required>
                </div>
                <div>
                    <label class="block text-xs font-semibold text-gray-500 mb-1">关门时间</label>
                    <input type="time" name="close_time" value="{{ close_time }}" class="w-full border border-gray-200 rounded-lg p-2 text-sm" required>
                </div>
                <div>
                    <label class="block text-xs font-semibold text-gray-500 mb-1">每周固定休息日</label>
                    <select name="closed_weekdays" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                        <option value="0" {% if closed_wd == '0' %}selected{% endif %}>周日休息</option>
                        <option value="1" {% if closed_wd == '1' %}selected{% endif %}>周一休息</option>
                        <option value="2" {% if closed_wd == '2' %}selected{% endif %}>周二休息</option>
                        <option value="-1" {% if closed_wd == '-1' %}selected{% endif %}>无固定休息日</option>
                    </select>
                </div>
                <div>
                    <label class="block text-xs font-semibold text-gray-500 mb-1">预约时段间隔</label>
                    <select name="slot_interval_minutes" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                        <option value="15" {% if slot_interval == '15' %}selected{% endif %}>每 15 分钟</option>
                        <option value="30" {% if slot_interval == '30' %}selected{% endif %}>每 30 分钟</option>
                        <option value="45" {% if slot_interval == '45' %}selected{% endif %}>每 45 分钟</option>
                        <option value="60" {% if slot_interval == '60' %}selected{% endif %}>每 60 分钟</option>
                    </select>
                </div>
                <div>
                    <label class="block text-xs font-semibold text-gray-500 mb-1">顾客最多可提前预约 (天)</label>
                    <input type="number" name="max_advance_days" value="{{ max_advance_days }}" min="1" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                </div>
                <div>
                    <label class="block text-xs font-semibold text-gray-500 mb-1">同发型师预约缓冲 (分钟)</label>
                    <input type="number" name="buffer_minutes" value="{{ buffer_minutes }}" min="0" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                </div>
                <div>
                    <button class="w-full bg-indigo-600 text-white font-bold py-2 rounded-lg hover:bg-indigo-700 text-sm">保存</button>
                </div>
            </form>

            <hr class="my-5 border-gray-100">
            <h3 class="font-bold text-sm text-gray-800 mb-2">临时休息日</h3>
            <form action="/admin/holiday/add" method="POST" class="flex gap-2 mb-3">
                <input type="date" name="date_str" class="border border-gray-200 rounded-lg p-2 text-sm" required>
                <input type="text" name="reason" placeholder="休息原因 (如: 公共假期)" class="border border-gray-200 rounded-lg p-2 text-sm flex-grow">
                <button class="bg-red-500 text-white px-4 py-2 rounded-lg font-bold text-sm hover:bg-red-600">添加闭店日</button>
            </form>
            <div class="flex flex-wrap gap-2">
                {% for h in holidays %}
                <span class="bg-red-50 text-red-700 px-3 py-1 rounded-full border border-red-200 text-xs flex items-center gap-2">
                    {{ h.date_str }} ({{ h.reason }})
                    <a href="/admin/holiday/delete/{{ h.id }}" class="font-bold hover:text-red-900">×</a>
                </span>
                {% else %}
                <span class="text-gray-400 text-xs">暂无临时闭店日</span>
                {% endfor %}
            </div>
        </div>

        <!-- 服务分类管理 -->
        <div class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
            <h2 class="text-lg font-bold text-gray-900 mb-1">🏷️ 服务分类管理</h2>
            <p class="text-xs text-gray-500 mb-4">这里的分类会出现在 POS 收银台的分类标签页，也是添加服务时可以选的分类标签</p>
            <div class="flex flex-wrap gap-2 mb-4">
                {% for c in categories %}
                <div class="flex items-center gap-1 bg-gray-50 border border-gray-100 rounded-full pl-3 pr-1 py-1">
                    <form action="/admin/categories/update/{{ c.id }}" method="POST" class="flex items-center">
                        <input type="text" name="name" value="{{ c.name }}" class="bg-transparent text-sm font-semibold w-20 focus:outline-none" onchange="this.form.requestSubmit()">
                    </form>
                    <a href="/admin/categories/delete/{{ c.id }}" onclick="return confirm('删除分类 {{ c.name }}？已使用该分类的服务不会被删除，只是分类标签会变回类型默认值。')" class="text-red-400 hover:text-red-600 font-bold text-xs px-1">×</a>
                </div>
                {% else %}
                <span class="text-gray-400 text-sm">暂无分类，先在下面添加一个</span>
                {% endfor %}
            </div>
            <form action="/admin/categories/add" method="POST" class="flex gap-2">
                <input type="text" name="name" placeholder="新分类名称，如: 美甲" class="border border-gray-200 rounded-lg p-2 text-sm flex-grow" required>
                <button class="bg-indigo-600 text-white px-4 py-2 rounded-lg font-bold text-sm hover:bg-indigo-700">添加分类</button>
            </form>
        </div>

        <!-- 新预约通知 -->
        <div class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
            <h2 class="text-lg font-bold text-gray-900 mb-1">🔔 新预约通知</h2>
            <p class="text-xs text-gray-500 mb-4">配置好 Telegram 或邮箱（可以只用一种，也可以两个都开），每次有顾客在线上预约成功，你会立刻收到通知。都是免费的，不需要额外付费服务。</p>
            <form action="/admin/notifications/update" method="POST" class="space-y-4 mb-3">
                <div>
                    <h3 class="text-sm font-bold text-gray-700 mb-2">方式一：Telegram（推荐，最快）</h3>
                    <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
                        <div>
                            <label class="block text-xs font-semibold text-gray-500 mb-1">Telegram Bot Token</label>
                            <input type="text" name="telegram_bot_token" value="{{ telegram_bot_token }}" placeholder="123456:ABC-DEF..." class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                        </div>
                        <div>
                            <label class="block text-xs font-semibold text-gray-500 mb-1">Telegram Chat ID</label>
                            <input type="text" name="telegram_chat_id" value="{{ telegram_chat_id }}" placeholder="例如: 123456789" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                        </div>
                    </div>
                </div>
                <div>
                    <h3 class="text-sm font-bold text-gray-700 mb-2">方式二：邮箱通知（用你自己的 Gmail 发送）</h3>
                    <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
                        <div>
                            <label class="block text-xs font-semibold text-gray-500 mb-1">发送用 Gmail 邮箱</label>
                            <input type="email" name="notify_gmail_address" value="{{ notify_gmail_address }}" placeholder="yourshop@gmail.com" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                        </div>
                        <div>
                            <label class="block text-xs font-semibold text-gray-500 mb-1">Gmail 应用专用密码</label>
                            <input type="text" name="notify_gmail_app_password" value="{{ notify_gmail_app_password }}" placeholder="16 位应用密码" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                        </div>
                        <div>
                            <label class="block text-xs font-semibold text-gray-500 mb-1">接收通知的邮箱 (留空则发到上面那个)</label>
                            <input type="email" name="notify_to_email" value="{{ notify_to_email }}" placeholder="me@example.com" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                        </div>
                    </div>
                </div>
                <div class="flex gap-2">
                    <button class="bg-indigo-600 text-white px-4 py-2 rounded-lg font-bold text-sm hover:bg-indigo-700">保存</button>
                    <a href="/admin/notifications/test" class="bg-gray-100 text-gray-700 px-4 py-2 rounded-lg font-bold text-sm hover:bg-gray-200">发送测试通知</a>
                </div>
            </form>
            <details class="text-xs text-gray-500 mb-2">
                <summary class="cursor-pointer font-semibold text-indigo-600">还没有 Telegram Bot Token？点这里看怎么获取（3 分钟搞定）</summary>
                <ol class="list-decimal list-inside mt-2 space-y-1">
                    <li>在 Telegram 搜索 <b>@BotFather</b>，点 Start，发送 <code>/newbot</code>，按提示取个名字，完成后会给你一个 Token（一长串数字和字母），复制填到上面</li>
                    <li>再搜索 <b>@userinfobot</b>，点 Start，它会回复你的 Chat ID（一串数字），复制填到上面</li>
                    <li>保存后点"发送测试通知"，Telegram 上找到你刚创建的机器人，应该会收到一条测试消息</li>
                </ol>
            </details>
            <details class="text-xs text-gray-500">
                <summary class="cursor-pointer font-semibold text-indigo-600">还没有 Gmail 应用专用密码？点这里看怎么获取</summary>
                <ol class="list-decimal list-inside mt-2 space-y-1">
                    <li>用你的 Gmail 账号登录 <b>myaccount.google.com/security</b>，先确认已经开启"两步验证"（没开的话先开，不然拿不到应用密码）</li>
                    <li>搜索 "应用专用密码" (App Passwords) 这个设置项，点进去创建一个新的，名字随便填（比如 "Salon"）</li>
                    <li>会生成一个 16 位的密码（没有空格那种形式），复制填到上面的"Gmail 应用专用密码"栏——注意不是你平时登录 Gmail 的密码</li>
                </ol>
            </details>
        </div>

        <!-- 语言 -->
        <div class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
            <h2 class="text-lg font-bold text-gray-900 mb-1">🌐 语言</h2>
            <p class="text-xs text-gray-500 mb-3">顾客预约页面固定为英文；后台导航栏和这个设置页面支持中英文切换，其余内部页面暂时仍是中文。</p>
            <div class="flex gap-2">
                <a href="/admin/set-lang/zh?next={{ request.path }}" class="px-4 py-2 rounded-lg text-sm font-bold {% if admin_lang == 'zh' %}bg-indigo-600 text-white{% else %}bg-gray-100 text-gray-600{% endif %}">中文</a>
                <a href="/admin/set-lang/en?next={{ request.path }}" class="px-4 py-2 rounded-lg text-sm font-bold {% if admin_lang == 'en' %}bg-indigo-600 text-white{% else %}bg-gray-100 text-gray-600{% endif %}">English</a>
            </div>
        </div>
    </div>
"""

@app.route("/admin/settings")
@admin_required
def admin_settings():
    open_time = get_setting("open_time", "10:00")
    close_time = get_setting("close_time", "20:00")
    closed_wd = get_setting("closed_weekdays", "1")
    slot_interval = get_setting("slot_interval_minutes", "30")
    max_advance_days = get_setting("max_advance_days", "30")
    buffer_minutes = get_setting("buffer_minutes", "0")
    telegram_bot_token = get_setting("telegram_bot_token", "")
    telegram_chat_id = get_setting("telegram_chat_id", "")
    notify_gmail_address = get_setting("notify_gmail_address", "")
    notify_gmail_app_password = get_setting("notify_gmail_app_password", "")
    notify_to_email = get_setting("notify_to_email", "")
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM holidays ORDER BY date_str DESC")
            holidays = cursor.fetchall()
            sync_service_categories(cursor)
            cursor.execute("SELECT * FROM service_categories ORDER BY name")
            categories = cursor.fetchall()
            conn.commit()
    return render_template_string(
        LAYOUT_TEMPLATE.replace("{% block content %}{% endblock %}", SETTINGS_TEMPLATE),
        open_time=open_time, close_time=close_time, closed_wd=closed_wd,
        slot_interval=slot_interval, max_advance_days=max_advance_days, buffer_minutes=buffer_minutes,
        holidays=holidays, categories=categories,
        telegram_bot_token=telegram_bot_token, telegram_chat_id=telegram_chat_id,
        notify_gmail_address=notify_gmail_address, notify_gmail_app_password=notify_gmail_app_password, notify_to_email=notify_to_email,
        test_result=request.args.get("test_result"),
        admin_lang=request.cookies.get("admin_lang", "zh"),
    )

@app.route("/admin/service/add", methods=["POST"])
@admin_required
def add_service():
    name = request.form.get("name")
    cat = request.form.get("category_type")
    sub_category = (request.form.get("sub_category") or "").strip() or cat
    if sub_category == "__new__" or not sub_category:
        sub_category = (request.form.get("new_category_name") or "").strip() or cat
    price = float(request.form.get("price", 0))
    duration = int(request.form.get("duration", 30))
    credit_value = float(request.form.get("credit_value", 0)) if cat == 'Packages' else 0.0
    stock_qty = int(request.form.get("stock_qty") or 0) if cat == 'Products' else None
    bookable_online = request.form.get("bookable_online") == "on"
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                INSERT INTO services (name, category_type, sub_category, price, duration, credit_value, stock_qty, bookable_online) 
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (name, cat, sub_category, price, duration, credit_value, stock_qty, bookable_online))
            if sub_category and sub_category not in ("Services", "Packages", "Products"):
                cursor.execute("INSERT INTO service_categories (name) VALUES (%s) ON CONFLICT (name) DO NOTHING", (sub_category,))
            conn.commit()
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/service/toggle_online/<int:id>")
@admin_required
def admin_service_toggle_online(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE services SET bookable_online = NOT COALESCE(bookable_online, TRUE) WHERE id = %s", (id,))
            conn.commit()
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/service/restock/<int:id>", methods=["POST"])
@admin_required
def admin_service_restock(id):
    delta = int(request.form.get("delta", 0) or 0)
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT stock_qty FROM services WHERE id = %s", (id,))
            row = cursor.fetchone()
            current = row["stock_qty"] if row and row["stock_qty"] is not None else 0
            new_qty = max(0, current + delta)
            cursor.execute("UPDATE services SET stock_qty = %s WHERE id = %s", (new_qty, id))
            conn.commit()
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/service/delete/<int:id>")
@admin_required
def delete_service(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            try:
                cursor.execute("DELETE FROM services WHERE id = %s", (id,))
                conn.commit()
            except Exception:
                # 这个服务已经有历史订单或预约引用了，真删会破坏历史记录，改成下架（不再显示/不能再选）而不是硬删
                conn.rollback()
                cursor.execute("UPDATE services SET is_active = FALSE, bookable_online = FALSE WHERE id = %s", (id,))
                conn.commit()
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/service/update/<int:id>", methods=["POST"])
@admin_required
def admin_service_update(id):
    name = request.form.get("name")
    cat = request.form.get("category_type")
    sub_category = (request.form.get("sub_category") or "").strip() or cat
    price = float(request.form.get("price", 0) or 0)
    duration = int(request.form.get("duration", 30) or 30)
    credit_value = float(request.form.get("credit_value", 0) or 0) if cat == 'Packages' else 0.0
    bookable_online = request.form.get("bookable_online") == "on"
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                UPDATE services SET name = %s, category_type = %s, sub_category = %s, price = %s,
                       duration = %s, credit_value = %s, bookable_online = %s
                WHERE id = %s
            """, (name, cat, sub_category, price, duration, credit_value, bookable_online, id))
            if sub_category and sub_category not in ("Services", "Packages", "Products"):
                cursor.execute("INSERT INTO service_categories (name) VALUES (%s) ON CONFLICT (name) DO NOTHING", (sub_category,))
            conn.commit()
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/service/reactivate/<int:id>")
@admin_required
def admin_service_reactivate(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE services SET is_active = TRUE WHERE id = %s", (id,))
            conn.commit()
    return redirect(url_for("admin_dashboard"))

@app.route("/admin/customers")
@admin_required
def admin_customers():
    sweep_and_commit()
    search_query = request.args.get("q", "").strip()
    selected_id = request.args.get("id", type=int)
    with get_db() as conn:
        with conn.cursor() as cursor:
            if search_query:
                cursor.execute("""
                    SELECT c.*, 
                           (SELECT COUNT(*) FROM appointments WHERE customer_id = c.id) as app_count,
                           (SELECT COUNT(*) FROM orders WHERE customer_id = c.id AND status = 'NORMAL') as order_count,
                           (SELECT MAX(created_at) FROM orders WHERE customer_id = c.id AND status = 'NORMAL') as last_order_at
                    FROM customers c 
                    WHERE c.name ILIKE %s OR c.phone ILIKE %s
                    ORDER BY c.id DESC
                """, (f"%{search_query}%", f"%{search_query}%"))
            else:
                cursor.execute("""
                    SELECT c.*, 
                           (SELECT COUNT(*) FROM appointments WHERE customer_id = c.id) as app_count,
                           (SELECT COUNT(*) FROM orders WHERE customer_id = c.id AND status = 'NORMAL') as order_count,
                           (SELECT MAX(created_at) FROM orders WHERE customer_id = c.id AND status = 'NORMAL') as last_order_at
                    FROM customers c 
                    ORDER BY c.id DESC
                """)
            customers = cursor.fetchall()

            if not selected_id and customers:
                selected_id = customers[0]["id"]

            selected_customer = None
            appointments = []
            orders = []
            credit_logs = []
            lots = []
            ref_info = None
            base_credit = 0.0
            if selected_id:
                cursor.execute("SELECT * FROM customers WHERE id = %s", (selected_id,))
                selected_customer = cursor.fetchone()
                if selected_customer:
                    cursor.execute("""
                        SELECT a.*, s.name as service_name FROM appointments a
                        JOIN services s ON a.service_id = s.id
                        WHERE a.customer_id = %s
                        ORDER BY a.start_time DESC LIMIT 10
                    """, (selected_id,))
                    appointments = cursor.fetchall()
                    cursor.execute("""
                        SELECT o.*, i.item_name, i.price FROM orders o 
                        LEFT JOIN order_items i ON o.id = i.order_id 
                        WHERE o.customer_id = %s 
                        ORDER BY o.created_at DESC LIMIT 15
                    """, (selected_id,))
                    orders = cursor.fetchall()
                    cursor.execute("SELECT * FROM credit_logs WHERE customer_id = %s ORDER BY id DESC LIMIT 10", (selected_id,))
                    credit_logs = cursor.fetchall()
                    cfg = load_ref_settings(cursor)
                    ensure_referral_code(cursor, selected_id)
                    ref_info = referral_overview(cursor, selected_id, cfg)
                    ref_info["link"] = (request.host_url.rstrip('/') + "/r/" + ref_info["code"]) if ref_info["code"] else ""
                    cursor.execute("""
                        SELECT r.status, c.name AS referrer_name FROM referrals r
                        JOIN customers c ON c.id = r.referrer_id WHERE r.referred_id = %s
                    """, (selected_id,))
                    ref_info["referred_by"] = cursor.fetchone()
                    cursor.execute("SELECT COUNT(*) FROM orders WHERE customer_id = %s AND status = 'NORMAL'", (selected_id,))
                    ref_info["can_set_referrer"] = (ref_info["referred_by"] is None and cursor.fetchone()["count"] == 0)
                    cursor.execute("""
                        SELECT * FROM credit_lots WHERE customer_id = %s AND remaining > 0.004
                        ORDER BY (expires_at IS NULL), expires_at, id
                    """, (selected_id,))
                    lots = cursor.fetchall()
                    base_credit = max(0.0, round(float(selected_customer["credits"] or 0) - sum(float(l["remaining"]) for l in lots), 2))

    return render_template_string(LAYOUT_TEMPLATE.replace("{% block content %}{% endblock %}", """
        {% if error %}<div class="mb-3 p-3 bg-red-50 border border-red-200 text-red-700 rounded-lg text-sm font-bold">⚠️ {{ error }}</div>{% endif %}
        {% if success %}<div class="mb-3 p-3 bg-green-50 border border-green-200 text-green-700 rounded-lg text-sm font-bold">✅ {{ success }}</div>{% endif %}
        <div class="flex flex-col md:flex-row gap-4" style="height: calc(100vh - 140px); min-height: 500px;">
            <!-- 左侧：会员列表 -->
            <div class="w-full md:w-80 flex-shrink-0 bg-white rounded-2xl shadow-sm border border-gray-100 flex flex-col overflow-hidden">
                <div class="p-4 border-b border-gray-100 space-y-2">
                    <div class="flex items-center justify-between">
                        <h2 class="font-bold text-gray-900">会员列表</h2>
                        <button onclick="document.getElementById('addMemberModal').classList.remove('hidden')" class="bg-indigo-600 text-white text-xs font-bold px-3 py-1.5 rounded-lg hover:bg-indigo-700">+ 添加</button>
                    </div>
                    <form action="/admin/customers" method="GET" class="flex gap-1">
                        <input type="text" name="q" value="{{ search_query }}" placeholder="搜姓名或手机号..." class="border border-gray-200 rounded-lg px-2.5 py-1.5 text-sm flex-grow">
                        {% if search_query %}<a href="/admin/customers" class="text-xs text-gray-400 font-bold px-2 flex items-center">×</a>{% endif %}
                    </form>
                </div>
                <div class="overflow-y-auto flex-grow">
                    {% for c in customers %}
                    <a href="/admin/customers?id={{ c.id }}{% if search_query %}&q={{ search_query }}{% endif %}" class="block px-4 py-3 border-b border-gray-50 hover:bg-gray-50 {% if selected_customer and c.id == selected_customer.id %}bg-indigo-50 border-l-4 border-l-indigo-600{% endif %}">
                        <div class="flex justify-between items-start">
                            <div class="min-w-0">
                                <div class="font-semibold text-gray-900 text-sm truncate">{{ c.name }}</div>
                                <div class="text-xs text-gray-400">{{ c.phone }}</div>
                            </div>
                            <div class="text-right flex-shrink-0 ml-2">
                                <div class="text-xs font-bold text-green-600">RM {{ "%.0f"|format(c.credits) }}</div>
                                <div class="text-[10px] text-gray-400">{{ c.last_order_at.split(' ')[0] if c.last_order_at else '-' }}</div>
                            </div>
                        </div>
                    </a>
                    {% else %}
                    <div class="p-6 text-center text-gray-400 text-sm">没有找到相关会员</div>
                    {% endfor %}
                </div>
            </div>

            <!-- 右侧：会员详情 -->
            <div class="flex-grow bg-white rounded-2xl shadow-sm border border-gray-100 overflow-y-auto">
                {% if selected_customer %}
                <div class="p-6 space-y-6">
                    <div class="flex flex-col sm:flex-row justify-between sm:items-center gap-3 border-b border-gray-100 pb-4">
                        <div>
                            <h2 class="text-xl font-extrabold text-gray-900">{{ selected_customer.name }}</h2>
                            <p class="text-sm text-gray-400">{{ selected_customer.phone }} · 专属链接码: {{ selected_customer.token }}</p>
                            <a href="/customer/{{ selected_customer.token }}" target="_blank" class="text-indigo-600 text-xs font-bold hover:underline">查看顾客专属页面 →</a>
                            <div class="flex gap-2 mt-2">
                                <button type="button" onclick="document.getElementById('editMemberModal').classList.remove('hidden')" class="bg-gray-100 text-gray-700 text-xs font-bold px-3 py-1.5 rounded-lg hover:bg-gray-200">✏️ 编辑资料</button>
                                <button type="button" onclick="document.getElementById('giftCreditModal').classList.remove('hidden')" class="bg-green-600 text-white text-xs font-bold px-3 py-1.5 rounded-lg hover:bg-green-700">🎁 赠送 Credit</button>
                            </div>
                        </div>
                        <div class="text-right">
                            <div class="text-xs text-gray-400">Credit 余额</div>
                            <div class="text-2xl font-extrabold text-green-600">RM {{ "%.2f"|format(selected_customer.credits) }}</div>
                        </div>
                    </div>

                    <div class="grid grid-cols-2 gap-3">
                        <div class="bg-gray-50 rounded-xl p-3 text-center">
                            <div class="text-lg font-extrabold text-gray-900">{{ appointments|length }}</div>
                            <div class="text-xs text-gray-400">近期预约</div>
                        </div>
                        <div class="bg-gray-50 rounded-xl p-3 text-center">
                            <div class="text-lg font-extrabold text-gray-900">{{ orders|selectattr('status', 'equalto', 'NORMAL')|list|length }}</div>
                            <div class="text-xs text-gray-400">近期销售笔数</div>
                        </div>
                    </div>

                    <div>
                        <h3 class="font-bold text-gray-800 text-sm mb-2">📅 近期预约</h3>
                        <div class="space-y-2">
                            {% for a in appointments %}
                            <div class="flex justify-between items-center bg-gray-50 rounded-lg p-3 text-sm">
                                <div>
                                    <div class="font-semibold text-indigo-600">{{ a.service_name }}</div>
                                    <div class="text-xs text-gray-500">{{ a.start_time }} ~ {{ a.end_time.split()[1] }} · {{ a.stylist }}</div>
                                </div>
                                <span class="text-[11px] font-bold px-2 py-1 rounded-full {% if a.status == 'CONFIRMED' %}bg-green-100 text-green-700{% elif a.status == 'CANCELLED' %}bg-red-100 text-red-600{% else %}bg-gray-100 text-gray-500{% endif %}">{{ a.status }}</span>
                            </div>
                            {% else %}
                            <p class="text-gray-400 text-sm">暂无预约记录</p>
                            {% endfor %}
                        </div>
                    </div>

                    <div>
                        <h3 class="font-bold text-gray-800 text-sm mb-2">🧾 近期销售 / 消费记录</h3>
                        <table class="w-full text-left border-collapse text-sm">
                            <thead><tr class="border-b border-gray-100 text-gray-400 text-xs"><th class="p-2">单号</th><th class="p-2">时间</th><th class="p-2">项目</th><th class="p-2">金额</th><th class="p-2">支付方式</th></tr></thead>
                            <tbody>
                                {% for o in orders %}
                                <tr class="border-b border-gray-50 {% if o.status == 'VOID' %}bg-red-50 text-gray-400 line-through{% endif %}">
                                    <td class="p-2 font-semibold">{{ o.order_no }}</td>
                                    <td class="p-2">{{ o.created_at }}</td>
                                    <td class="p-2">{{ o.item_name }}</td>
                                    <td class="p-2 font-semibold">RM {{ "%.2f"|format(o.price) }}</td>
                                    <td class="p-2">{{ '已作废' if o.status == 'VOID' else o.payment_details }}</td>
                                </tr>
                                {% else %}
                                <tr><td colspan="5" class="p-3 text-gray-400">暂无消费订单</td></tr>
                                {% endfor %}
                            </tbody>
                        </table>
                    </div>

                    <div class="bg-purple-50 border border-purple-100 rounded-xl p-4 space-y-4">
                        <h3 class="font-bold text-purple-800 text-sm">🎁 推荐 & Credit 有效期</h3>

                        <div class="text-sm text-gray-700 space-y-1">
                            {% if ref_info.code %}
                            <div>邀请码：<b class="font-mono">{{ ref_info.code }}</b></div>
                            <div class="text-xs text-gray-500 break-all">邀请链接：{{ ref_info.link }}</div>
                            {% else %}
                            <div class="text-xs text-gray-500">邀请码：顾客第一次消费后自动生成</div>
                            {% endif %}
                            <div>
                                推荐人：
                                {% if ref_info.referred_by %}
                                    <b>{{ ref_info.referred_by.referrer_name }}</b>
                                    <span class="text-xs {% if ref_info.referred_by.status == 'REWARDED' %}text-green-600{% elif ref_info.referred_by.status == 'PENDING' %}text-amber-600{% else %}text-red-500{% endif %}">
                                        （{% if ref_info.referred_by.status == 'REWARDED' %}已奖励{% elif ref_info.referred_by.status == 'PENDING' %}等首单付款{% else %}已拒绝{% endif %}）
                                    </span>
                                {% else %}
                                    <span class="text-gray-400">无</span>
                                {% endif %}
                            </div>
                            {% if ref_info.can_set_referrer %}
                            <form action="/admin/customer/referrer/{{ selected_customer.id }}" method="POST" class="flex gap-2 pt-1">
                                <input type="text" name="referrer_input" placeholder="补填推荐人邀请码或电话（仅限还没消费过的新客）" class="flex-grow border border-gray-200 rounded-lg p-2 text-xs" required>
                                <button class="bg-purple-600 text-white px-3 py-2 rounded-lg text-xs font-bold hover:bg-purple-700">设置</button>
                            </form>
                            {% endif %}
                        </div>

                        {% if ref_info.code %}
                        <div class="text-xs text-gray-700 bg-white rounded-lg p-3 space-y-1">
                            <div class="font-bold text-purple-800">当前周期的推荐进度{% if ref_info.cycle_end %}（{{ ref_info.cycle_end }} 刷新）{% endif %}</div>
                            <div>有效推荐：<b>{{ ref_info.joined }}</b> 位{% if ref_info.pending %} · {{ ref_info.pending }} 位等首单付款{% endif %}</div>
                            <div>消费满 RM{{ "%g"|format(ref_info.min5) }} 的朋友：<b>{{ ref_info.q5 }}/{{ ref_info.need5 }}</b>（达标奖励 RM{{ "%g"|format(ref_info.amt5) }}）</div>
                            <div>消费满 RM{{ "%g"|format(ref_info.min20) }} 的朋友：<b>{{ ref_info.q20 }}/{{ ref_info.need20 }}</b>（达标奖励 RM{{ "%g"|format(ref_info.amt20) }}）</div>
                        </div>
                        {% endif %}

                        <div class="bg-white rounded-lg p-3 space-y-2">
                            <div class="font-bold text-xs text-purple-800">Credit 明细与有效期</div>
                            {% if base_credit > 0 %}
                            <form action="/admin/customer/base-valid/{{ selected_customer.id }}" method="POST" class="flex flex-wrap items-center gap-2 text-xs">
                                <span class="text-gray-700">储值 Credit（目前不过期）<b>RM {{ "%.2f"|format(base_credit) }}</b></span>
                                <input type="hidden" name="amount" value="{{ base_credit }}">
                                <span class="text-gray-500">设置有效期至</span>
                                <input type="date" name="expires_at" class="border border-gray-200 rounded-lg p-1.5" required>
                                <button class="bg-gray-800 text-white px-2.5 py-1.5 rounded-lg font-bold hover:bg-black">设置</button>
                            </form>
                            {% else %}
                            <div class="text-xs text-gray-400">没有不过期的储值 Credit</div>
                            {% endif %}
                            {% for l in lots %}
                            <form action="/admin/lot/update/{{ l.id }}" method="POST" class="flex flex-wrap items-center gap-2 text-xs border-t border-gray-100 pt-2">
                                <span class="text-gray-700 min-w-[170px]"><b>RM {{ "%.2f"|format(l.remaining) }}</b> · {{ lot_labels.get(l.kind, l.kind) }}</span>
                                <span class="text-gray-500">到期日</span>
                                <input type="date" name="expires_at" value="{{ l.expires_at or '' }}" class="border border-gray-200 rounded-lg p-1.5">
                                <button class="bg-gray-100 text-gray-700 px-2.5 py-1.5 rounded-lg font-bold hover:bg-gray-200">保存</button>
                                <span class="text-[10px] text-gray-400">留空 = 不过期</span>
                            </form>
                            {% endfor %}
                        </div>
                    </div>

                    <div>
                        <h3 class="font-bold text-gray-800 text-sm mb-2">🎁 Credit 记录（赠送 / 到期）</h3>
                        <div class="space-y-2">
                            {% for l in credit_logs %}
                            <div class="flex justify-between items-center bg-gray-50 rounded-lg p-3 text-sm">
                                <div>
                                    <div class="font-semibold {% if l.amount >= 0 %}text-green-600{% else %}text-red-500{% endif %}">{{ '+' if l.amount >= 0 else '-' }} RM {{ "%.2f"|format(l.amount|abs) }}</div>
                                    <div class="text-xs text-gray-500">{{ l.reason }}</div>
                                </div>
                                <div class="text-xs text-gray-400">{{ l.created_at }}</div>
                            </div>
                            {% else %}
                            <p class="text-gray-400 text-sm">暂无赠送记录</p>
                            {% endfor %}
                        </div>
                    </div>
                </div>
                {% else %}
                <div class="h-full flex items-center justify-center text-gray-400 text-sm">从左侧选择一位会员查看详情，或先添加一位新会员</div>
                {% endif %}
            </div>
        </div>

        <!-- 添加会员弹窗 -->
        <div id="addMemberModal" class="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 hidden">
            <div class="bg-white p-6 rounded-2xl shadow-xl max-w-sm w-full">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-lg font-bold text-gray-900">手动添加会员档案</h3>
                    <button onclick="document.getElementById('addMemberModal').classList.add('hidden')" class="text-gray-400 font-bold text-xl">&times;</button>
                </div>
                <form action="/admin/customer/add" method="POST">
                    <div class="mb-3">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">会员姓名</label>
                        <input type="text" name="name" class="w-full border border-gray-200 rounded-lg p-2 text-sm" required>
                    </div>
                    <div class="mb-3">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">电话号码 (唯一凭证)</label>
                        <input type="text" name="phone" class="w-full border border-gray-200 rounded-lg p-2 text-sm" required>
                    </div>
                    <div class="mb-3">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">推荐人邀请码或电话（选填，朋友介绍来的新客）</label>
                        <input type="text" name="referrer_input" placeholder="例如: SARA7K2X 或 推荐人电话" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                    </div>
                    <div class="mb-4">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">初始赠送 Credit (RM)</label>
                        <input type="number" step="0.01" name="credits" class="w-full border border-gray-200 rounded-lg p-2 text-sm" value="0.00">
                    </div>
                    <button class="w-full bg-indigo-600 text-white font-bold py-2.5 rounded-lg hover:bg-indigo-700 text-sm">保存会员</button>
                </form>
            </div>
        </div>

        {% if selected_customer %}
        <!-- 编辑会员资料弹窗 -->
        <div id="editMemberModal" class="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 hidden">
            <div class="bg-white p-6 rounded-2xl shadow-xl max-w-sm w-full">
                <div class="flex justify-between items-center mb-4">
                    <h3 class="text-lg font-bold text-gray-900">编辑会员资料</h3>
                    <button onclick="document.getElementById('editMemberModal').classList.add('hidden')" class="text-gray-400 font-bold text-xl">&times;</button>
                </div>
                <form action="/admin/customer/update/{{ selected_customer.id }}" method="POST">
                    <div class="mb-3">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">会员姓名</label>
                        <input type="text" name="name" value="{{ selected_customer.name }}" class="w-full border border-gray-200 rounded-lg p-2 text-sm" required>
                    </div>
                    <div class="mb-4">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">电话号码</label>
                        <input type="text" name="phone" value="{{ selected_customer.phone }}" class="w-full border border-gray-200 rounded-lg p-2 text-sm" required>
                    </div>
                    <button class="w-full bg-indigo-600 text-white font-bold py-2.5 rounded-lg hover:bg-indigo-700 text-sm">保存修改</button>
                </form>
            </div>
        </div>

        <!-- 赠送 Credit 弹窗 -->
        <div id="giftCreditModal" class="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 hidden">
            <div class="bg-white p-6 rounded-2xl shadow-xl max-w-sm w-full">
                <div class="flex justify-between items-center mb-1">
                    <h3 class="text-lg font-bold text-gray-900">🎁 赠送 Credit</h3>
                    <button onclick="document.getElementById('giftCreditModal').classList.add('hidden')" class="text-gray-400 font-bold text-xl">&times;</button>
                </div>
                <p class="text-xs text-gray-400 mb-4">{{ selected_customer.name }} · 目前余额 RM {{ "%.2f"|format(selected_customer.credits) }}</p>
                <form action="/admin/customer/credit/{{ selected_customer.id }}" method="POST">
                    <div class="mb-3">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">赠送金额 (RM)</label>
                        <input type="number" step="0.01" min="0.01" name="amount" class="w-full border border-gray-200 rounded-lg p-2 text-sm" required>
                    </div>
                    <div class="mb-3">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">有效期（月，0 = 不过期）</label>
                        <input type="number" min="0" name="valid_months" value="0" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                    </div>
                    <div class="mb-4">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">原因（会记录下来）</label>
                        <input type="text" name="reason" value="Free credit" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                    </div>
                    <button class="w-full bg-green-600 text-white font-bold py-2.5 rounded-lg hover:bg-green-700 text-sm">确认赠送</button>
                </form>
            </div>
        </div>
        {% endif %}
    """), customers=customers, search_query=search_query, selected_customer=selected_customer, appointments=appointments, orders=orders, credit_logs=credit_logs, lots=lots, ref_info=ref_info, base_credit=base_credit, lot_labels=LOT_KIND_LABELS, error=request.args.get("error"), success=request.args.get("success"))

@app.route("/admin/customer/add", methods=["POST"])
@admin_required
def admin_add_customer():
    name = request.form.get("name")
    phone = request.form.get("phone")
    credits = float(request.form.get("credits", 0))
    referrer_input = (request.form.get("referrer_input") or "").strip()
    token = secrets.token_hex(8)
    new_id = None
    msg_args = {}
    with get_db() as conn:
        with conn.cursor() as cursor:
            try:
                cursor.execute("INSERT INTO customers (name, phone, token, credits) VALUES (%s, %s, %s, %s) RETURNING id", (name, phone, token, credits))
                new_id = cursor.fetchone()["id"]
                conn.commit()
            except:
                conn.rollback()
            if new_id and referrer_input:
                ok, msg = link_referral(cursor, new_id, referrer_input)
                conn.commit()
                msg_args = {"success": msg} if ok else {"error": msg}
    if new_id:
        return redirect(url_for("admin_customers", id=new_id, **msg_args))
    return redirect(url_for("admin_customers"))

@app.route("/admin/customer/update/<int:id>", methods=["POST"])
@admin_required
def admin_customer_update(id):
    name = (request.form.get("name") or "").strip()
    phone = (request.form.get("phone") or "").strip()
    if not name or not phone:
        return redirect(url_for("admin_customers", id=id, error="姓名和电话都不能为空"))
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM customers WHERE phone = %s AND id != %s", (phone, id))
            if cursor.fetchone():
                return redirect(url_for("admin_customers", id=id, error="这个电话号码已经属于另一位会员了"))
            cursor.execute("UPDATE customers SET name = %s, phone = %s WHERE id = %s", (name, phone, id))
            conn.commit()
    return redirect(url_for("admin_customers", id=id, success="会员资料已更新"))

@app.route("/admin/customer/credit/<int:id>", methods=["POST"])
@admin_required
def admin_customer_add_credit(id):
    try:
        amount = round(float(request.form.get("amount", 0) or 0), 2)
    except ValueError:
        amount = 0
    try:
        months = max(0, int(float(request.form.get("valid_months", 0) or 0)))
    except ValueError:
        months = 0
    reason = (request.form.get("reason") or "").strip() or "Free credit"
    if amount <= 0:
        return redirect(url_for("admin_customers", id=id, error="赠送金额必须大于 0"))
    with get_db() as conn:
        with conn.cursor() as cursor:
            lot_id, exp = grant_credit_lot(cursor, id, amount, "gift", reason, months)
            conn.commit()
    tail = f"，{exp} 到期" if exp else "，不过期"
    return redirect(url_for("admin_customers", id=id, success=f"已赠送 RM {amount:.2f} Credit{tail}"))

@app.route("/admin/customer/detail/<int:id>")
@admin_required
def admin_customer_detail(id):
    # 旧的会员详情单独页面已经合并进 /admin/customers 的左右分栏视图，这里做个跳转保持旧链接可用
    return redirect(url_for("admin_customers", id=id))

ADMIN_APPOINTMENTS_TEMPLATE = """
<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Dew Hair Salon - 预约管理</title>
    <script src="https://cdn.tailwindcss.com"></script>
</head>
<body class="bg-gray-100 min-h-screen">
    <nav class="bg-indigo-600 text-white p-4 shadow-md">
        <div class="container mx-auto flex justify-between items-center">
            <h1 class="text-xl font-bold">Dew Hair Salon 管理后台</h1>
            <div class="flex space-x-2 text-sm font-bold">
                <a href="/admin/pos" class="hover:bg-indigo-700 px-2 py-1 rounded">POS 收银</a>
                <a href="/admin/appointments" class="hover:bg-indigo-700 px-2 py-1 rounded bg-indigo-800">预约管理</a>
                <a href="/admin/customers" class="hover:bg-indigo-700 px-2 py-1 rounded">会员与历史记录</a>
                <a href="/admin/orders" class="hover:bg-indigo-700 px-2 py-1 rounded">订单历史</a>
                <a href="/admin" class="hover:bg-indigo-700 px-2 py-1 rounded">营业、项目与员工</a>
                <a href="/admin/staff" class="hover:bg-indigo-700 px-2 py-1 rounded">员工与佣金管理</a>
                <a href="/admin/reports" class="hover:bg-indigo-700 px-2 py-1 rounded">90天报表</a>
                <a href="/admin/payroll" class="hover:bg-indigo-700 px-2 py-1 rounded">薪资报表</a>
                <a href="/admin/referrals" class="hover:bg-indigo-700 px-2 py-1 rounded">🎁 推荐与Credit</a>
                <a href="/admin/settings" class="hover:bg-indigo-700 px-2 py-1 rounded">⚙️ 设置</a>
                <a href="/" target="_blank" class="bg-green-600 px-2 py-1 rounded hover:bg-green-700">🔗 顾客预约页面</a>
                <a href="/admin/logout" class="bg-red-500 px-2 py-1 rounded hover:bg-red-600">退出</a>
            </div>
        </div>
    </nav>
    <main class="container mx-auto p-6">
        {% if error %}
        <div class="mb-4 p-3 bg-red-100 text-red-700 rounded-lg text-sm font-bold border border-red-300">⚠️ {{ error }}</div>
        {% endif %}
        <div class="bg-white p-6 rounded-xl shadow-md mb-6">
            <div class="flex flex-col md:flex-row justify-between items-start md:items-center mb-6 gap-4 border-b pb-4">
                <h2 class="text-xl font-extrabold text-indigo-600">预约记录与时间轴管理</h2>
                <div class="flex items-center gap-3">
                    <label class="text-sm font-bold text-gray-700">切换日期：</label>
                    <input type="date" id="admin_date_picker" value="{{ selected_date }}" class="border rounded-lg p-2 font-medium" onchange="changeAdminDate(this.value)">
                    <button onclick="changeAdminDate('{{ today_str }}')" class="bg-gray-200 hover:bg-gray-300 text-gray-800 px-3 py-2 rounded-lg text-sm font-bold">今天</button>
                    <button onclick="jumpAdminDays(14)" class="bg-gray-200 hover:bg-gray-300 text-gray-800 px-3 py-2 rounded-lg text-sm font-bold">+14天</button>
                    <button onclick="openAdminBookModal()" class="bg-indigo-600 hover:bg-indigo-700 text-white px-4 py-2 rounded-lg text-sm font-bold shadow">+ 手动代客预约</button>
                </div>
            </div>

            <div class="mb-6">
                <div class="flex gap-2 overflow-x-auto pb-2">
                    {% for d in date_strip %}
                    <a href="/admin/appointments?date={{ d.date_str }}" class="flex-shrink-0 w-24 p-3 rounded-xl border text-center transition {% if d.date_str == selected_date %}bg-indigo-600 text-white border-indigo-600 shadow-md font-bold{% else %}bg-white text-gray-700 hover:border-indigo-400{% endif %}">
                        <div class="text-xs opacity-80">{{ d.weekday }}</div>
                        <div class="text-sm font-bold my-1">{{ d.display_date }}</div>
                        <div class="text-[10px] bg-opacity-25 py-0.5 px-1 rounded {% if d.date_str == selected_date %}bg-indigo-800 text-white{% else %}bg-gray-100 text-gray-600{% endif %}">
                            {{ d.count }} 场预约
                        </div>
                    </a>
                    {% endfor %}
                </div>
            </div>

            <div class="flex items-center justify-end gap-2 mb-3">
                <button onclick="showView('timeline')" id="btn-view-timeline" class="text-xs font-bold px-3 py-1.5 rounded-lg bg-indigo-600 text-white">📅 时间轴视图</button>
                <button onclick="showView('list')" id="btn-view-list" class="text-xs font-bold px-3 py-1.5 rounded-lg bg-gray-100 text-gray-600">📋 列表视图</button>
            </div>

            <!-- 时间轴视图（默认） -->
            <div id="view-timeline">
                {% if timeline_columns %}
                <div class="overflow-x-auto border border-gray-100 rounded-xl">
                    <div class="flex" style="min-width: {{ 64 + timeline_columns|length * 200 }}px;">
                        <!-- 左侧时间刻度列 -->
                        <div class="flex-shrink-0 w-16 relative border-r border-gray-100 bg-gray-50" style="height: {{ timeline_height + 40 }}px;">
                            <div class="h-10 border-b border-gray-100"></div>
                            <div class="relative" style="height: {{ timeline_height }}px;">
                                {% for hm in hour_marks %}
                                <div class="absolute left-0 right-0 text-[10px] text-gray-400 font-semibold px-1 -translate-y-1/2" style="top: {{ "%.0f"|format(hm.top) }}px;">{{ hm.label }}</div>
                                {% endfor %}
                            </div>
                        </div>
                        <!-- 每位发型师一列 -->
                        {% for col in timeline_columns %}
                        <div class="flex-shrink-0 border-r border-gray-100 last:border-r-0" style="width: 200px;">
                            <div class="h-10 flex items-center gap-2 px-3 border-b border-gray-100 bg-gray-50 sticky top-0">
                                <div class="w-6 h-6 rounded-full flex items-center justify-center text-[11px] font-bold" style="background:{{ col.color.bg }}; color:{{ col.color.text }};">{{ col.name[0] }}</div>
                                <div class="min-w-0">
                                    <div class="text-xs font-bold text-gray-800 truncate">{{ col.name }}</div>
                                    <div class="text-[10px] text-gray-400 truncate">{{ col.title }}</div>
                                </div>
                            </div>
                            <div class="relative cursor-copy" onclick="openBookingAtTime(event, '{{ col.key }}')" style="height: {{ timeline_height }}px; background-image: repeating-linear-gradient(to bottom, #f3f4f6 0, #f3f4f6 1px, transparent 1px, transparent {{ "%.0f"|format(60 * 1.6) }}px);">
                                {% for hm in hour_marks %}
                                <div class="absolute left-0 right-0 border-t border-gray-100" style="top: {{ "%.0f"|format(hm.top) }}px;"></div>
                                {% endfor %}
                                {% for block in timeline_blocks.get(col.key, []) %}
                                <div onclick="event.stopPropagation();" class="absolute left-1 right-1 rounded-lg border-l-4 px-2 py-1 overflow-hidden shadow-sm hover:shadow-md transition cursor-default" style="top: {{ "%.0f"|format(block.top) }}px; height: {{ "%.0f"|format(block.height) }}px; background:{{ block.color.bg }}; border-color:{{ block.color.border }};">
                                    <div class="flex justify-between items-start gap-1">
                                        <div class="min-w-0 cursor-pointer" onclick="openCustQuickModal('{{ block.customer_id }}', '{{ block.customer_name|e }}', '{{ block.customer_phone }}', '{{ block.id }}', '{{ block.stylist }}', '{{ block.start_date }}', '{{ block.start_hm }}')">
                                            <div class="text-[11px] font-bold truncate underline decoration-dotted" style="color:{{ block.color.text }};">{{ block.customer_name }}</div>
                                            <div class="text-[10px] text-gray-600 truncate">{{ block.service_name }}</div>
                                            <div class="text-[9px] text-gray-400">{{ block.time_range }}</div>
                                        </div>
                                        <div class="flex flex-col items-end gap-0.5 flex-shrink-0">
                                            <button type="button" onclick="event.stopPropagation(); openRescheduleModal('{{ block.id }}', '{{ block.stylist }}', '{{ block.start_date }}', '{{ block.start_hm }}')" class="text-[11px] font-bold text-amber-500 hover:text-amber-700">✏️</button>
                                            <a href="/admin/appointment/whatsapp/{{ block.id }}" onclick="event.stopPropagation();" target="_blank" class="text-[11px] font-bold text-green-500 hover:text-green-700">💬</a>
                                            <a href="/admin/appointment/delete/{{ block.id }}" onclick="event.stopPropagation(); return confirm('确定取消此预约吗？')" class="text-[11px] font-bold text-red-400 hover:text-red-600">×</a>
                                        </div>
                                    </div>
                                </div>
                                {% endfor %}
                            </div>
                        </div>
                        {% endfor %}
                    </div>
                </div>
                {% else %}
                <div class="p-8 text-center text-gray-400 border border-gray-100 rounded-xl">还没有添加发型师，先去「员工与佣金管理」添加员工，时间轴才会有列可以显示。</div>
                {% endif %}
            </div>

            <!-- 列表视图（备用，方便一次看细节/电话） -->
            <div id="view-list" class="hidden overflow-x-auto">
                <table class="w-full text-left border-collapse">
                    <thead>
                        <tr class="border-b bg-gray-50 text-gray-700 text-sm">
                            <th class="p-3">时间段</th>
                            <th class="p-3">顾客姓名</th>
                            <th class="p-3">电话</th>
                            <th class="p-3">服务项目</th>
                            <th class="p-3">发型师</th>
                            <th class="p-3">状态</th>
                            <th class="p-3">操作</th>
                        </tr>
                    </thead>
                    <tbody>
                        {% for app in appointments %}
                        <tr class="border-b hover:bg-gray-50">
                            <td class="p-3 font-bold text-indigo-600">{{ app.start_time.split()[1] }} ~ {{ app.end_time.split()[1] }}</td>
                            <td class="p-3 font-bold text-indigo-600 cursor-pointer underline decoration-dotted" onclick="openCustQuickModal('{{ app.customer_id }}', '{{ app.customer_name|e }}', '{{ app.customer_phone }}', '{{ app.id }}', '{{ app.stylist }}', '{{ app.start_time.split(' ')[0] }}', '{{ app.start_time.split(' ')[1] }}')">{{ app.customer_name }}</td>
                            <td class="p-3 text-gray-600">{{ app.customer_phone }}</td>
                            <td class="p-3">{{ app.service_name }}</td>
                            <td class="p-3 font-medium text-gray-800">{{ app.stylist }}</td>
                            <td class="p-3"><span class="bg-green-100 text-green-800 px-2 py-1 rounded text-xs font-bold">{{ app.status }}</span></td>
                            <td class="p-3 flex gap-2 items-center">
                                <button type="button" onclick="openRescheduleModal('{{ app.id }}', '{{ app.stylist }}', '{{ app.start_time.split(' ')[0] }}', '{{ app.start_time.split(' ')[1] }}')" class="bg-amber-500 text-white px-2.5 py-1 rounded text-xs font-bold hover:bg-amber-600">✏️ 改期</button>
                                <a href="/admin/appointment/whatsapp/{{ app.id }}" target="_blank" class="bg-green-600 text-white px-2.5 py-1 rounded text-xs font-bold hover:bg-green-700">💬 WhatsApp</a>
                                <a href="/admin/appointment/delete/{{ app.id }}" onclick="return confirm('确定取消此预约吗？')" class="text-red-500 hover:text-red-700 text-sm font-bold">删除</a>
                            </td>
                        </tr>
                        {% else %}
                        <tr><td colspan="7" class="p-8 text-center text-gray-400">该日期 ({{ selected_date }}) 暂无预约记录</td></tr>
                        {% endfor %}
                    </tbody>
                </table>
            </div>
        </div>
    </main>

    <!-- 后台代客预约弹窗 -->
    <div id="adminBookModal" class="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 hidden">
        <div class="bg-white p-6 rounded-xl shadow-xl max-w-lg w-full max-h-[90vh] overflow-y-auto">
            <div class="flex justify-between items-center mb-4 border-b pb-2">
                <h3 class="text-lg font-bold text-indigo-600">后台手动代客预约</h3>
                <button onclick="closeAdminBookModal()" class="text-gray-500 font-bold text-xl">&times;</button>
            </div>
            <form action="/admin/appointment/add" method="POST">
                <div class="mb-3 relative">
                    <label class="block text-sm font-bold mb-1">搜索已有会员 (输入姓名或电话，留空则下方手动填新客资料)</label>
                    <input type="text" id="admin_cust_search" oninput="filterAdminCustomerList(this)" onfocus="filterAdminCustomerList(this)" placeholder="输入姓名或电话搜索..." autocomplete="off" class="w-full border rounded p-2 text-sm">
                    <div id="admin_cust_dropdown" class="hidden absolute z-20 bg-white border rounded-lg shadow-lg max-h-48 overflow-y-auto w-full mt-1"></div>
                </div>
                <div class="grid grid-cols-2 gap-3 mb-3">
                    <div>
                        <label class="block text-sm font-bold mb-1">顾客姓名</label>
                        <input type="text" name="customer_name" id="admin_cust_name" class="w-full border rounded p-2 text-sm" required>
                    </div>
                    <div>
                        <label class="block text-sm font-bold mb-1">顾客电话</label>
                        <input type="text" name="customer_phone" id="admin_cust_phone" class="w-full border rounded p-2 text-sm" required>
                    </div>
                </div>
                <div class="mb-3">
                    <label class="block text-sm font-bold mb-1">选择服务项目</label>
                    <select name="service_id" class="w-full border rounded p-2 text-sm" required>
                        {% for s in services %}
                        <option value="{{ s.id }}">{{ s.name }} (RM {{ "%.2f"|format(s.price) }} / {{ s.duration }}分钟)</option>
                        {% endfor %}
                    </select>
                </div>
                <div class="mb-3">
                    <label class="block text-sm font-bold mb-1">选择发型师</label>
                    <select name="stylist" id="modal_stylist_select" class="w-full border rounded p-2 text-sm" required>
                        {% for st in stylists %}
                        <option value="{{ st.name }} ({{ st.title }})">{{ st.name }} ({{ st.title }})</option>
                        {% endfor %}
                    </select>
                </div>
                <div class="grid grid-cols-2 gap-3 mb-4">
                    <div>
                        <label class="block text-sm font-bold mb-1">预约日期</label>
                        <input type="date" name="booking_date" id="modal_date_input" value="{{ selected_date }}" class="w-full border rounded p-2 text-sm" required>
                    </div>
                    <div>
                        <label class="block text-sm font-bold mb-1">预约时间段</label>
                        <select name="booking_time" id="modal_time_select" class="w-full border rounded p-2 text-sm" required>
                            {% for t in timeslots %}
                            <option value="{{ t }}">{{ t }}</option>
                            {% endfor %}
                        </select>
                    </div>
                </div>
                <div class="flex justify-end gap-2">
                    <button type="button" onclick="closeAdminBookModal()" class="bg-gray-300 px-4 py-2 rounded text-sm font-bold">取消</button>
                    <button type="submit" class="bg-indigo-600 text-white px-4 py-2 rounded text-sm font-bold hover:bg-indigo-700">确认添加预约</button>
                </div>
            </form>
        </div>
    </div>

    <!-- 顾客快捷操作弹窗 -->
    <div id="custQuickModal" class="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 hidden">
        <div class="bg-white p-6 rounded-2xl shadow-xl max-w-xs w-full">
            <div class="flex justify-between items-start mb-4">
                <div>
                    <div id="cq_name" class="font-bold text-gray-900 text-lg"></div>
                    <div id="cq_phone" class="text-sm text-gray-400"></div>
                </div>
                <button onclick="closeCustQuickModal()" class="text-gray-400 font-bold text-xl">&times;</button>
            </div>
            <div class="space-y-2">
                <button type="button" id="cq_reschedule_btn" onclick="openRescheduleFromQuickModal()" class="w-full bg-amber-500 text-white text-center font-bold py-2.5 rounded-lg hover:bg-amber-600 text-sm">✏️ 改期（换时间/发型师）</button>
                <a id="cq_pos_link" href="#" class="block bg-green-600 text-white text-center font-bold py-2.5 rounded-lg hover:bg-green-700 text-sm">💳 收银开单</a>
                <a id="cq_profile_link" href="#" class="block bg-indigo-600 text-white text-center font-bold py-2.5 rounded-lg hover:bg-indigo-700 text-sm">👤 查看会员资料</a>
                <a id="cq_whatsapp_link" href="#" target="_blank" class="block bg-gray-100 text-gray-700 text-center font-bold py-2.5 rounded-lg hover:bg-gray-200 text-sm">💬 发送预约详情 (WhatsApp)</a>
                <a id="cq_cancel_link" href="#" onclick="return confirm('确定取消此预约吗？')" class="block bg-red-50 text-red-600 text-center font-bold py-2.5 rounded-lg hover:bg-red-100 text-sm">取消预约</a>
            </div>
        </div>
    </div>

    <!-- 改期弹窗 -->
    <div id="rescheduleModal" class="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 hidden">
        <div class="bg-white p-6 rounded-2xl shadow-xl max-w-sm w-full">
            <div class="flex justify-between items-center mb-4">
                <h3 class="text-lg font-bold text-amber-600">✏️ 改期</h3>
                <button type="button" onclick="closeRescheduleModal()" class="text-gray-400 font-bold text-xl">&times;</button>
            </div>
            <form id="rescheduleForm" method="POST">
                <div class="mb-3">
                    <label class="block text-sm font-bold mb-1">发型师</label>
                    <select name="stylist" id="reschedule_stylist" class="w-full border rounded p-2 text-sm" required>
                        {% for st in stylists %}
                        <option value="{{ st.name }} ({{ st.title }})">{{ st.name }} ({{ st.title }})</option>
                        {% endfor %}
                    </select>
                </div>
                <div class="grid grid-cols-2 gap-3 mb-4">
                    <div>
                        <label class="block text-sm font-bold mb-1">新日期</label>
                        <input type="date" name="booking_date" id="reschedule_date" class="w-full border rounded p-2 text-sm" required>
                    </div>
                    <div>
                        <label class="block text-sm font-bold mb-1">新时间</label>
                        <select name="booking_time" id="reschedule_time" class="w-full border rounded p-2 text-sm" required>
                            {% for t in timeslots %}
                            <option value="{{ t }}">{{ t }}</option>
                            {% endfor %}
                        </select>
                    </div>
                </div>
                <div class="flex justify-end gap-2">
                    <button type="button" onclick="closeRescheduleModal()" class="bg-gray-300 px-4 py-2 rounded text-sm font-bold">取消</button>
                    <button type="submit" class="bg-amber-500 text-white px-4 py-2 rounded text-sm font-bold hover:bg-amber-600">确认改期</button>
                </div>
            </form>
        </div>
    </div>

    <script>
        let cqCurrentAppointment = null;
        function openCustQuickModal(customerId, name, phone, appointmentId, stylist, startDate, startHm) {
            document.getElementById('cq_name').innerText = name;
            document.getElementById('cq_phone').innerText = phone;
            document.getElementById('cq_pos_link').href = '/admin/pos?customer_id=' + customerId;
            document.getElementById('cq_profile_link').href = '/admin/customers?id=' + customerId;
            document.getElementById('cq_whatsapp_link').href = '/admin/appointment/whatsapp/' + appointmentId;
            document.getElementById('cq_cancel_link').href = '/admin/appointment/delete/' + appointmentId;
            cqCurrentAppointment = {id: appointmentId, stylist: stylist, date: startDate, time: startHm};
            document.getElementById('custQuickModal').classList.remove('hidden');
        }
        function closeCustQuickModal() {
            document.getElementById('custQuickModal').classList.add('hidden');
        }
        function openRescheduleFromQuickModal() {
            if (!cqCurrentAppointment) return;
            closeCustQuickModal();
            openRescheduleModal(cqCurrentAppointment.id, cqCurrentAppointment.stylist, cqCurrentAppointment.date, cqCurrentAppointment.time);
        }
        function openRescheduleModal(appointmentId, stylist, date, time) {
            document.getElementById('rescheduleForm').action = '/admin/appointment/reschedule/' + appointmentId;
            const stylistSelect = document.getElementById('reschedule_stylist');
            for (const opt of stylistSelect.options) { if (opt.value === stylist) { stylistSelect.value = stylist; break; } }
            document.getElementById('reschedule_date').value = date;
            const timeSelect = document.getElementById('reschedule_time');
            for (const opt of timeSelect.options) { if (opt.value === time) { timeSelect.value = time; break; } }
            document.getElementById('rescheduleModal').classList.remove('hidden');
        }
        function closeRescheduleModal() {
            document.getElementById('rescheduleModal').classList.add('hidden');
        }
    </script>

    <script>
        const TIMELINE_DAY_START_MIN = {{ day_start_min }};
        const TIMELINE_PX_PER_MIN = {{ px_per_min }};
        const TIMELINE_SLOT_INTERVAL = {{ slot_interval_min }};

        function changeAdminDate(dateStr) { window.location.href = "/admin/appointments?date=" + dateStr; }
        function jumpAdminDays(n) {
            const current = new Date('{{ selected_date }}T00:00:00');
            current.setDate(current.getDate() + n);
            const y = current.getFullYear(), m = String(current.getMonth()+1).padStart(2,'0'), d = String(current.getDate()).padStart(2,'0');
            changeAdminDate(`${y}-${m}-${d}`);
        }
        function openAdminBookModal() { document.getElementById('adminBookModal').classList.remove('hidden'); }
        function closeAdminBookModal() { document.getElementById('adminBookModal').classList.add('hidden'); }

        function openBookingAtTime(event, stylistKey) {
            const rect = event.currentTarget.getBoundingClientRect();
            const clickY = event.clientY - rect.top;
            let minutesFromOpen = clickY / TIMELINE_PX_PER_MIN;
            // 对齐到最近的预约时段间隔，比如每 30 分钟一格
            minutesFromOpen = Math.round(minutesFromOpen / TIMELINE_SLOT_INTERVAL) * TIMELINE_SLOT_INTERVAL;
            const totalMin = TIMELINE_DAY_START_MIN + minutesFromOpen;
            const hh = String(Math.floor(totalMin / 60)).padStart(2, '0');
            const mm = String(totalMin % 60).padStart(2, '0');
            const timeStr = hh + ':' + mm;

            const stylistSelect = document.getElementById('modal_stylist_select');
            for (const opt of stylistSelect.options) {
                if (opt.value === stylistKey) { stylistSelect.value = stylistKey; break; }
            }
            const timeSelect = document.getElementById('modal_time_select');
            let matched = false;
            for (const opt of timeSelect.options) {
                if (opt.value === timeStr) { timeSelect.value = timeStr; matched = true; break; }
            }
            if (!matched && timeSelect.options.length > 0) {
                timeSelect.selectedIndex = 0; // 点到的时间超出范围时，兜底选第一个可选时段
            }
            openAdminBookModal();
        }
        function showView(view) {
            document.getElementById('view-timeline').classList.toggle('hidden', view !== 'timeline');
            document.getElementById('view-list').classList.toggle('hidden', view !== 'list');
            document.getElementById('btn-view-timeline').className = 'text-xs font-bold px-3 py-1.5 rounded-lg ' + (view === 'timeline' ? 'bg-indigo-600 text-white' : 'bg-gray-100 text-gray-600');
            document.getElementById('btn-view-list').className = 'text-xs font-bold px-3 py-1.5 rounded-lg ' + (view === 'list' ? 'bg-indigo-600 text-white' : 'bg-gray-100 text-gray-600');
        }
        const ADMIN_CUSTOMERS = {{ customers_json|safe }};
        function filterAdminCustomerList(input) {
            const query = input.value.trim().toLowerCase();
            const dropdown = document.getElementById('admin_cust_dropdown');
            if (!query) { dropdown.classList.add('hidden'); dropdown.innerHTML = ''; return; }
            const matches = ADMIN_CUSTOMERS.filter(c =>
                c.name.toLowerCase().includes(query) || c.phone.includes(query)
            ).slice(0, 8);
            if (matches.length === 0) {
                dropdown.innerHTML = '<div class="px-3 py-2 text-sm text-gray-400">没有找到匹配的会员</div>';
                dropdown.classList.remove('hidden');
                return;
            }
            dropdown.innerHTML = matches.map(c =>
                `<div onclick="selectAdminCustomer(${c.id})" class="px-3 py-2 hover:bg-indigo-50 cursor-pointer text-sm border-b last:border-b-0">
                    <span class="font-semibold">${c.name}</span> <span class="text-gray-400">(${c.phone})</span>
                 </div>`
            ).join('');
            dropdown.classList.remove('hidden');
        }
        function selectAdminCustomer(id) {
            const c = ADMIN_CUSTOMERS.find(x => x.id === id);
            if (!c) return;
            document.getElementById('admin_cust_search').value = c.name + ' (' + c.phone + ')';
            document.getElementById('admin_cust_name').value = c.name;
            document.getElementById('admin_cust_phone').value = c.phone;
            document.getElementById('admin_cust_dropdown').classList.add('hidden');
        }
        document.addEventListener('click', function(e) {
            if (!e.target.closest('#admin_cust_search') && !e.target.closest('#admin_cust_dropdown')) {
                document.getElementById('admin_cust_dropdown').classList.add('hidden');
            }
        });
    </script>
</body>
</html>
"""

@app.route("/admin/appointments")
@admin_required
def admin_appointments():
    selected_date = request.args.get("date", get_current_date())
    today_str = get_current_date()
    date_strip = []
    base_dt = datetime.strptime(selected_date, "%Y-%m-%d")
    max_advance_days = get_int_setting("max_advance_days", 30, minimum=1)
    strip_days_total = max(21, max_advance_days + 10)  # 往前留几天缓冲，往后覆盖到最大可提前预约的天数，方便直接滑动到很远的日期
    start_loop = base_dt - timedelta(days=5)
    
    end_loop = start_loop + timedelta(days=strip_days_total - 1)
    with get_db() as conn:
        with conn.cursor() as cursor:
            # 一次性查出整个范围内每天的预约数量，避免逐天单独查询造成的多次网络往返
            cursor.execute("""
                SELECT LEFT(start_time, 10) as day_str, COUNT(*) as cnt
                FROM appointments
                WHERE status = 'CONFIRMED' AND start_time >= %s AND start_time < %s
                GROUP BY LEFT(start_time, 10)
            """, (start_loop.strftime("%Y-%m-%d"), (end_loop + timedelta(days=1)).strftime("%Y-%m-%d")))
            counts_map = {row["day_str"]: row["cnt"] for row in cursor.fetchall()}

            for i in range(strip_days_total):
                d = start_loop + timedelta(days=i)
                d_str = d.strftime("%Y-%m-%d")
                wd_map = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
                wd_str = wd_map[d.weekday()]
                if d_str == today_str: wd_str = "今天"
                cnt = counts_map.get(d_str, 0)
                date_strip.append({"date_str": d_str, "display_date": d.strftime("%m-%d"), "weekday": wd_str, "count": cnt})
                
            cursor.execute("""
                SELECT a.*, c.name as customer_name, c.phone as customer_phone, s.name as service_name 
                FROM appointments a 
                JOIN customers c ON a.customer_id = c.id 
                JOIN services s ON a.service_id = s.id 
                WHERE a.start_time LIKE %s
                ORDER BY a.start_time ASC
            """, (f"{selected_date}%",))
            appointments = cursor.fetchall()
            
            cursor.execute("SELECT * FROM services WHERE category_type != 'Packages' AND COALESCE(is_active, TRUE) = TRUE")
            services = cursor.fetchall()
            cursor.execute("SELECT * FROM stylists")
            stylists = cursor.fetchall()
            cursor.execute("SELECT * FROM customers")
            customers = cursor.fetchall()
        
    open_time_str = get_setting("open_time", "10:00")
    close_time_str = get_setting("close_time", "20:00")
    slot_interval_min = get_int_setting("slot_interval_minutes", 30, minimum=5)
    timeslots = []
    st = datetime.strptime(open_time_str, "%H:%M")
    et = datetime.strptime(close_time_str, "%H:%M")
    while st <= et:
        timeslots.append(st.strftime("%H:%M"))
        st += timedelta(minutes=slot_interval_min)
    COLOR_PALETTE = [
        {"bg": "#eef2ff", "border": "#6366f1", "text": "#4338ca"},  # indigo
        {"bg": "#ecfeff", "border": "#06b6d4", "text": "#0e7490"},  # cyan
        {"bg": "#fef3c7", "border": "#f59e0b", "text": "#b45309"},  # amber
        {"bg": "#fce7f3", "border": "#ec4899", "text": "#be185d"},  # pink
        {"bg": "#dcfce7", "border": "#22c55e", "text": "#15803d"},  # green
        {"bg": "#ede9fe", "border": "#8b5cf6", "text": "#6d28d9"},  # violet
    ]
    PX_PER_MIN = 1.6

    def hm_to_min(hm_str):
        h, m = hm_str.split(":")
        return int(h) * 60 + int(m)

    day_start_min = hm_to_min(open_time_str)
    day_end_min = hm_to_min(close_time_str)
    timeline_height = max(1, (day_end_min - day_start_min)) * PX_PER_MIN

    # 每位发型师一列，顺序固定；用「姓名 (职级)」当作匹配预约记录的 key
    timeline_columns = []
    col_key_lookup = {}
    for i, s in enumerate(stylists):
        key = f"{s['name']} ({s['title']})"
        col = {"key": key, "name": s["name"], "title": s["title"], "color": COLOR_PALETTE[i % len(COLOR_PALETTE)]}
        timeline_columns.append(col)
        col_key_lookup[key] = col

    # 小时刻度线（每小时一条，顶部对齐营业时间）；如果开门时间不是整点，额外加一条精确的开门时间刻度
    hour_marks = []
    if day_start_min % 60 != 0:
        hour_marks.append({"label": open_time_str, "top": 0})
    h_min = (day_start_min // 60) * 60
    if h_min < day_start_min:
        h_min += 60
    while h_min <= day_end_min:
        hour_marks.append({"label": f"{h_min // 60:02d}:00", "top": (h_min - day_start_min) * PX_PER_MIN})
        h_min += 60

    other_col_needed = False
    timeline_blocks = {col["key"]: [] for col in timeline_columns}
    for a in appointments:
        start_hm = a["start_time"].split(" ")[1]
        end_hm = a["end_time"].split(" ")[1]
        start_min = hm_to_min(start_hm)
        end_min = hm_to_min(end_hm)
        top_px = max(0, (start_min - day_start_min) * PX_PER_MIN)
        height_px = max(22, (end_min - start_min) * PX_PER_MIN)
        block = {
            "id": a["id"], "customer_id": a["customer_id"], "customer_name": a["customer_name"], "customer_phone": a["customer_phone"],
            "service_name": a["service_name"], "status": a["status"], "stylist": a["stylist"],
            "time_range": f"{start_hm} - {end_hm}", "top": top_px, "height": height_px,
            "start_date": a["start_time"].split(" ")[0], "start_hm": start_hm,
        }
        col = col_key_lookup.get(a["stylist"])
        if col:
            block["color"] = col["color"]
            timeline_blocks[a["stylist"]].append(block)
        else:
            other_col_needed = True
            block["color"] = {"bg": "#f3f4f6", "border": "#9ca3af", "text": "#4b5563"}
            timeline_blocks.setdefault("__other__", []).append(block)
    if other_col_needed:
        timeline_columns.append({"key": "__other__", "name": "Other", "title": "已删除/未匹配员工", "color": {"bg": "#f3f4f6", "border": "#9ca3af", "text": "#4b5563"}})

    customers_json = json.dumps([{"id": c["id"], "name": c["name"], "phone": c["phone"]} for c in customers])
    return render_template_string(ADMIN_APPOINTMENTS_TEMPLATE, appointments=appointments, date_strip=date_strip, selected_date=selected_date, today_str=today_str, services=services, stylists=stylists, customers=customers, timeslots=timeslots, error=request.args.get("error"), timeline_columns=timeline_columns, timeline_blocks=timeline_blocks, timeline_height=timeline_height, hour_marks=hour_marks, customers_json=customers_json, day_start_min=day_start_min, px_per_min=PX_PER_MIN, slot_interval_min=slot_interval_min)

@app.route("/admin/appointment/add", methods=["POST"])
@admin_required
def admin_add_appointment():
    service_id = request.form.get("service_id")
    stylist = request.form.get("stylist")
    b_date = request.form.get("booking_date")
    b_time = request.form.get("booking_time")
    c_name = request.form.get("customer_name")
    c_phone = request.form.get("customer_phone")
    buffer_minutes = get_int_setting("buffer_minutes", 0, minimum=0)
    
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT duration FROM services WHERE id = %s", (service_id,))
            srv = cursor.fetchone()
            duration = srv["duration"] if srv else 30
            start_dt = datetime.strptime(f"{b_date} {b_time}", "%Y-%m-%d %H:%M")
            end_dt = start_dt + timedelta(minutes=duration)
            start_str = start_dt.strftime("%Y-%m-%d %H:%M")
            end_str = end_dt.strftime("%Y-%m-%d %H:%M")

            if find_conflicting_appointment(cursor, stylist, start_str, end_str, buffer_minutes=buffer_minutes):
                return redirect(url_for("admin_appointments", date=b_date, error="该发型师这个时间段已经有预约了，请换个时间或发型师！"))
            
            cursor.execute("SELECT id FROM customers WHERE phone = %s", (c_phone,))
            cust = cursor.fetchone()
            if not cust:
                token = secrets.token_hex(8)
                cursor.execute("INSERT INTO customers (name, phone, token) VALUES (%s, %s, %s) RETURNING id", (c_name, c_phone, token))
                cust_id = cursor.fetchone()["id"]
            else:
                cust_id = cust["id"]
                
            cursor.execute("INSERT INTO appointments (customer_id, service_id, stylist, start_time, end_time) VALUES (%s, %s, %s, %s, %s)", (cust_id, service_id, stylist, start_str, end_str))
            conn.commit()
        
    return redirect(url_for("admin_appointments", date=b_date))

@app.route("/admin/appointment/reschedule/<int:id>", methods=["POST"])
@admin_required
def admin_appointment_reschedule(id):
    b_date = request.form.get("booking_date")
    b_time = request.form.get("booking_time")
    new_stylist = request.form.get("stylist")
    buffer_minutes = get_int_setting("buffer_minutes", 0, minimum=0)

    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT a.*, s.duration FROM appointments a
                JOIN services s ON a.service_id = s.id
                WHERE a.id = %s
            """, (id,))
            appt = cursor.fetchone()
            if not appt:
                return redirect(url_for("admin_appointments", error="找不到这个预约"))

            stylist = new_stylist or appt["stylist"]
            duration = appt["duration"] or 30
            start_dt = datetime.strptime(f"{b_date} {b_time}", "%Y-%m-%d %H:%M")
            end_dt = start_dt + timedelta(minutes=duration)
            start_str = start_dt.strftime("%Y-%m-%d %H:%M")
            end_str = end_dt.strftime("%Y-%m-%d %H:%M")

            if find_conflicting_appointment(cursor, stylist, start_str, end_str, exclude_id=id, buffer_minutes=buffer_minutes):
                return redirect(url_for("admin_appointments", date=b_date, error="改期失败：该发型师这个新时间段已经有其他预约了"))

            cursor.execute(
                "UPDATE appointments SET stylist = %s, start_time = %s, end_time = %s WHERE id = %s",
                (stylist, start_str, end_str, id)
            )
            conn.commit()

    return redirect(url_for("admin_appointments", date=b_date))

@app.route("/admin/appointment/delete/<int:id>")
@admin_required
def delete_appointment(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM appointments WHERE id = %s", (id,))
            conn.commit()
    return redirect(url_for("admin_appointments"))

@app.route("/admin/appointment/whatsapp/<int:id>")
@admin_required
def admin_appointment_whatsapp(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT a.*, c.name as customer_name, c.phone as customer_phone, c.token as customer_token, s.name as service_name
                FROM appointments a
                JOIN customers c ON a.customer_id = c.id
                JOIN services s ON a.service_id = s.id
                WHERE a.id = %s
            """, (id,))
            appt = cursor.fetchone()
            if not appt:
                return "Appointment not found", 404

    portal_link = request.host_url.rstrip('/') + f"/customer/{appt['customer_token']}"
    msg = (
        f"🌟 *Dew Hair Salon - Booking Confirmation* 🌟\n\n"
        f"Hello *{appt['customer_name']}*,\n"
        f"Your appointment has been confirmed:\n\n"
        f"💇 *Service:* {appt['service_name']}\n"
        f"💈 *Stylist:* {appt['stylist']}\n"
        f"🕐 *Time:* {appt['start_time']} - {appt['end_time'].split(' ')[1]}\n\n"
        f"🔗 *Manage your booking here:*\n{portal_link}\n\n"
        f"See you soon!"
    )
    phone = "".join(filter(str.isdigit, appt['customer_phone']))
    if phone.startswith('0'):
        phone = '6' + phone
    wa_url = f"https://api.whatsapp.com/send?phone={phone}&text={urllib.parse.quote(msg)}"
    return redirect(wa_url)

# ==========================================
# 推荐奖励 + 有效期 Credit
# ==========================================
REF_DEFAULTS = {
    "ref_enabled": "1",
    "ref_reward_amount": "20",          # 朋友首单付款后，推荐人得到的 Credit
    "ref_reward_valid_months": "6",
    "ref_reward_min_spend": "0",        # 朋友首单最低消费（0 = 没有最低消费）
    "ref_cycle_months": "12",           # 里程碑周期：从推荐人的第一位有效推荐开始算，满这么多个月自动刷新
    "ref_bonus5_count": "5",
    "ref_bonus5_amount": "50",
    "ref_bonus5_min_spend": "288",
    "ref_bonus5_valid_months": "6",
    "ref_bonus20_count": "20",
    "ref_bonus20_amount": "600",
    "ref_bonus20_min_spend": "288",
    "ref_bonus20_valid_months": "12",
    "ref_monthly_cap": "0",             # 每位推荐人每月最多拿几次 RM20 奖励（0 = 不设上限）
    "expiry_alert_days": "10",          # Credit 到期前几天开始提醒你跟进
    "topup_valid_months": "0",          # 顾客自己充值的 Credit 默认有效期（0 = 不过期，可以在会员页单独调整）
}

GIFT_LOT_KINDS = ("R20", "B5", "B20", "gift")
LOT_KIND_LABELS = {"R20": "推荐奖励", "B5": "5位里程碑奖励", "B20": "20位里程碑奖励", "gift": "赠送", "topup": "储值"}
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉容易看错的 0/O/1/I

def today_my():
    return datetime.now(MY_TZ).date()

def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()

def add_months(d, n):
    y = d.year + (d.month - 1 + n) // 12
    m = (d.month - 1 + n) % 12 + 1
    day = min(d.day, calendar.monthrange(y, m)[1])
    return d.replace(year=y, month=m, day=day)

def cfg_float(cfg, key):
    try:
        return float(cfg.get(key, REF_DEFAULTS[key]))
    except (ValueError, TypeError):
        return float(REF_DEFAULTS[key])

def cfg_int(cfg, key):
    try:
        return int(float(cfg.get(key, REF_DEFAULTS[key])))
    except (ValueError, TypeError):
        return int(float(REF_DEFAULTS[key]))

def load_ref_settings(cursor):
    cfg = dict(REF_DEFAULTS)
    cursor.execute("SELECT key, value FROM settings WHERE key = ANY(%s)", (list(REF_DEFAULTS.keys()),))
    for r in cursor.fetchall():
        cfg[r["key"]] = r["value"]
    return cfg

def mask_name(name):
    name = (name or "").strip()
    return (name[:1] + "***") if name else "***"

def sweep_expired_credits(cursor):
    """把已经过期的有效期 Credit 从顾客余额里扣掉（谁打开页面谁触发，不需要定时任务）。调用后需要 commit"""
    today_str = today_my().strftime("%Y-%m-%d")
    cursor.execute("""
        SELECT id, customer_id, remaining FROM credit_lots
        WHERE remaining > 0.004 AND expires_at IS NOT NULL AND expires_at < %s
    """, (today_str,))
    rows = cursor.fetchall()
    for r in rows:
        cursor.execute("UPDATE customers SET credits = GREATEST(0, COALESCE(credits, 0) - %s) WHERE id = %s", (r["remaining"], r["customer_id"]))
        cursor.execute("UPDATE credit_lots SET remaining = 0, expired = TRUE WHERE id = %s", (r["id"],))
        cursor.execute(
            "INSERT INTO credit_logs (customer_id, amount, reason, created_at) VALUES (%s, %s, %s, %s)",
            (r["customer_id"], -float(r["remaining"]), "Credit expired", get_current_time())
        )
    return len(rows)

def sweep_and_commit():
    with get_db() as conn:
        with conn.cursor() as cursor:
            n = sweep_expired_credits(cursor)
            conn.commit()
    return n

def grant_credit_lot(cursor, customer_id, amount, kind, reason, months, order_id=None, referral_id=None):
    """发一张有（或没有）有效期的 Credit 券：同时加到顾客余额，并记进 Credit 记录"""
    amount = round(float(amount), 2)
    expires_at = None
    if months and int(months) > 0:
        expires_at = add_months(today_my(), int(months)).strftime("%Y-%m-%d")
    cursor.execute("UPDATE customers SET credits = COALESCE(credits, 0) + %s WHERE id = %s", (amount, customer_id))
    cursor.execute("""
        INSERT INTO credit_lots (customer_id, amount, remaining, kind, reason, created_at, expires_at, order_id, referral_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
    """, (customer_id, amount, amount, kind, reason, get_current_time(), expires_at, order_id, referral_id))
    lot_id = cursor.fetchone()["id"]
    log_reason = reason + (f" (valid until {expires_at})" if expires_at else "")
    cursor.execute(
        "INSERT INTO credit_logs (customer_id, amount, reason, created_at) VALUES (%s, %s, %s, %s)",
        (customer_id, amount, log_reason, get_current_time())
    )
    return lot_id, expires_at

def allocate_credit_to_lots(cursor, customer_id, order_id, amount):
    """用储值付款时：先用快到期的 Credit，再用不过期的赠送券，剩下的才是不过期的储值。
    customers.credits 总额在外面已经扣了，这里只负责记录每张券用了多少（作废订单时按原券退回）"""
    today_str = today_my().strftime("%Y-%m-%d")
    left = round(float(amount), 2)
    cursor.execute("""
        SELECT id, remaining FROM credit_lots
        WHERE customer_id = %s AND remaining > 0.004 AND (expires_at IS NULL OR expires_at >= %s)
        ORDER BY (expires_at IS NULL), expires_at ASC, id ASC
    """, (customer_id, today_str))
    for lot in cursor.fetchall():
        if left <= 0.004:
            break
        use = round(min(float(lot["remaining"]), left), 2)
        cursor.execute("UPDATE credit_lots SET remaining = remaining - %s WHERE id = %s", (use, lot["id"]))
        cursor.execute("INSERT INTO credit_lot_usage (order_id, lot_id, amount) VALUES (%s, %s, %s)", (order_id, lot["id"], use))
        left = round(left - use, 2)

def ensure_referral_code(cursor, customer_id):
    """消费过（至少一笔正常订单）的顾客才有邀请码；没有就自动生成"""
    cursor.execute("SELECT name, referral_code FROM customers WHERE id = %s", (customer_id,))
    c = cursor.fetchone()
    if not c:
        return None
    if c["referral_code"]:
        return c["referral_code"]
    cursor.execute("SELECT COUNT(*) FROM orders WHERE customer_id = %s AND status = 'NORMAL'", (customer_id,))
    if cursor.fetchone()["count"] == 0:
        return None
    prefix = "".join(ch for ch in (c["name"] or "").upper() if ch in CODE_ALPHABET)[:4]
    n = max(4, 8 - len(prefix))
    for _ in range(20):
        code = prefix + "".join(secrets.choice(CODE_ALPHABET) for _ in range(n))
        cursor.execute("SELECT 1 FROM customers WHERE referral_code = %s", (code,))
        if not cursor.fetchone():
            cursor.execute("UPDATE customers SET referral_code = %s WHERE id = %s", (code, customer_id))
            return code
    return None

def find_referrer(cursor, text):
    """用邀请码或电话找推荐人（推荐人必须是消费过的会员）"""
    t = (text or "").strip()
    if not t:
        return None
    cursor.execute("SELECT id, name, phone FROM customers WHERE referral_code = %s", (t.upper(),))
    r = cursor.fetchone()
    if r:
        return r
    digits = "".join(ch for ch in t if ch.isdigit())
    if len(digits) >= 9:
        cursor.execute("""
            SELECT id, name, phone FROM customers
            WHERE RIGHT(regexp_replace(phone, '[^0-9]', '', 'g'), 9) = %s
        """, (digits[-9:],))
        r = cursor.fetchone()
        if r:
            cursor.execute("SELECT COUNT(*) FROM orders WHERE customer_id = %s AND status = 'NORMAL'", (r["id"],))
            if cursor.fetchone()["count"] > 0:
                return r
    return None

def link_referral(cursor, referred_id, referrer_text, cfg=None):
    """记录「谁推荐了这位顾客」。只有新客（没有推荐人、没有付过款）才能被推荐。返回 (是否成功, 提示文字)"""
    cfg = cfg or load_ref_settings(cursor)
    if cfg.get("ref_enabled") != "1":
        return False, "推荐功能目前是关闭的"
    referrer = find_referrer(cursor, referrer_text)
    if not referrer:
        return False, "找不到这位推荐人（需要是已经消费过的会员的邀请码或电话）"
    if referrer["id"] == referred_id:
        return False, "不能推荐自己"
    cursor.execute("SELECT 1 FROM referrals WHERE referred_id = %s", (referred_id,))
    if cursor.fetchone():
        return False, "这位顾客已经有推荐人了"
    cursor.execute("SELECT COUNT(*) FROM orders WHERE customer_id = %s AND status = 'NORMAL'", (referred_id,))
    if cursor.fetchone()["count"] > 0:
        return False, "这位顾客已经消费过，不算新客"
    cursor.execute(
        "INSERT INTO referrals (referrer_id, referred_id, status, created_at) VALUES (%s, %s, 'PENDING', %s)",
        (referrer["id"], referred_id, get_current_time())
    )
    return True, f"已记录推荐人：{referrer['name']}"

def evaluate_referral_bonuses(cursor, referrer_id, cfg):
    """检查推荐人在当前周期里有没有达到 5 位 / 20 位里程碑（朋友累计真钱消费要达到最低消费），达到就发奖励，每个周期每种只发一次"""
    msgs = []
    cursor.execute("SELECT ref_cycle_start FROM customers WHERE id = %s", (referrer_id,))
    row = cursor.fetchone()
    cs = row["ref_cycle_start"] if row else None
    if not cs:
        return msgs
    cyc = cfg_int(cfg, "ref_cycle_months") or 12
    if add_months(parse_date(cs), cyc) <= today_my():
        return msgs
    cursor.execute("""
        SELECT r.id, COALESCE(SUM(o.total_amount), 0) AS spend
        FROM referrals r
        LEFT JOIN orders o ON o.customer_id = r.referred_id AND o.status = 'NORMAL' AND o.payment_details != %s
        WHERE r.referrer_id = %s AND r.cycle_start = %s AND r.status = 'REWARDED'
        GROUP BY r.id
    """, (CREDIT_PAY_METHOD, referrer_id, cs))
    spends = [float(r["spend"]) for r in cursor.fetchall()]
    for kind, key in (("B5", "ref_bonus5"), ("B20", "ref_bonus20")):
        need = cfg_int(cfg, key + "_count")
        amount = cfg_float(cfg, key + "_amount")
        min_spend = cfg_float(cfg, key + "_min_spend")
        months = cfg_int(cfg, key + "_valid_months")
        if need <= 0 or amount <= 0:
            continue
        qualified = sum(1 for s in spends if s + 0.001 >= min_spend)
        if qualified < need:
            continue
        cursor.execute("SELECT 1 FROM referral_rewards WHERE referrer_id = %s AND cycle_start = %s AND kind = %s", (referrer_id, cs, kind))
        if cursor.fetchone():
            continue
        lot_id, exp = grant_credit_lot(cursor, referrer_id, amount, kind, f"Referral bonus: {need} friends", months)
        cursor.execute("""
            INSERT INTO referral_rewards (referrer_id, cycle_start, kind, amount, lot_id, created_at)
            VALUES (%s, %s, %s, %s, %s, %s)
        """, (referrer_id, cs, kind, amount, lot_id, get_current_time()))
        msgs.append(f"🏆 推荐人达成 {need} 位（朋友消费满 RM{min_spend:g}），额外发放 RM{amount:g} Credit")
    return msgs

def process_referral_after_order(cursor, customer_id, order_id, order_total, pay_method, cfg):
    """每一笔真钱付款的订单之后调用：朋友首单付款 → 给推荐人发 RM20；之后每笔消费都会重新检查 5 位 / 20 位里程碑"""
    msgs = []
    if cfg.get("ref_enabled") != "1" or pay_method == CREDIT_PAY_METHOD:
        return msgs
    cursor.execute("SELECT * FROM referrals WHERE referred_id = %s", (customer_id,))
    ref = cursor.fetchone()
    if not ref or ref["status"] == "REJECTED":
        return msgs
    referrer_id = ref["referrer_id"]
    today = today_my()
    today_str = today.strftime("%Y-%m-%d")
    if ref["status"] == "PENDING":
        if order_total + 0.001 < cfg_float(cfg, "ref_reward_min_spend"):
            return msgs
        cap = cfg_int(cfg, "ref_monthly_cap")
        if cap > 0:
            cursor.execute(
                "SELECT COUNT(*) FROM referrals WHERE referrer_id = %s AND status = 'REWARDED' AND rewarded_at LIKE %s",
                (referrer_id, today.strftime("%Y-%m") + "%")
            )
            if cursor.fetchone()["count"] >= cap:
                cursor.execute("UPDATE referrals SET status = 'REJECTED', note = %s WHERE id = %s", ("超过每月上限", ref["id"]))
                return ["⚠️ 推荐人本月已达奖励上限，这次推荐不发奖励"]
        cursor.execute("SELECT ref_cycle_start FROM customers WHERE id = %s", (referrer_id,))
        cs = cursor.fetchone()["ref_cycle_start"]
        cyc = cfg_int(cfg, "ref_cycle_months") or 12
        if not cs or add_months(parse_date(cs), cyc) <= today:
            cs = today_str  # 新的周期：从这一位新推荐开始算
            cursor.execute("UPDATE customers SET ref_cycle_start = %s WHERE id = %s", (cs, referrer_id))
        amount = cfg_float(cfg, "ref_reward_amount")
        lot_id = None
        if amount > 0:
            cursor.execute("SELECT name FROM customers WHERE id = %s", (customer_id,))
            fname = cursor.fetchone()["name"]
            lot_id, exp = grant_credit_lot(
                cursor, referrer_id, amount, "R20", f"Referral reward: {mask_name(fname)}",
                cfg_int(cfg, "ref_reward_valid_months"), referral_id=ref["id"]
            )
        cursor.execute("""
            UPDATE referrals SET status = 'REWARDED', first_order_id = %s, reward_lot_id = %s, rewarded_at = %s, cycle_start = %s
            WHERE id = %s
        """, (order_id, lot_id, today_str, cs, ref["id"]))
        if amount > 0:
            msgs.append(f"🎁 已给推荐人发放 RM{amount:g} Credit")
    msgs += evaluate_referral_bonuses(cursor, referrer_id, cfg)
    return msgs

def revoke_referral(cursor, referral_id, reason):
    """拒绝/撤销一笔推荐：把还没用掉的奖励 Credit 收回"""
    cursor.execute("SELECT * FROM referrals WHERE id = %s", (referral_id,))
    ref = cursor.fetchone()
    if not ref or ref["status"] == "REJECTED":
        return False
    if ref["reward_lot_id"]:
        cursor.execute("SELECT id, customer_id, remaining FROM credit_lots WHERE id = %s", (ref["reward_lot_id"],))
        lot = cursor.fetchone()
        if lot and float(lot["remaining"]) > 0.004:
            cursor.execute("UPDATE customers SET credits = GREATEST(0, COALESCE(credits, 0) - %s) WHERE id = %s", (lot["remaining"], lot["customer_id"]))
            cursor.execute("UPDATE credit_lots SET remaining = 0 WHERE id = %s", (lot["id"],))
            cursor.execute(
                "INSERT INTO credit_logs (customer_id, amount, reason, created_at) VALUES (%s, %s, %s, %s)",
                (lot["customer_id"], -float(lot["remaining"]), "Referral reward revoked", get_current_time())
            )
    cursor.execute("UPDATE referrals SET status = 'REJECTED', note = %s WHERE id = %s", (reason, referral_id))
    return True

def referral_overview(cursor, customer_id, cfg):
    """给顾客页面 / 会员页用：邀请码、当前周期进度、朋友列表（名字只显示第一个字）"""
    cursor.execute("SELECT referral_code, ref_cycle_start FROM customers WHERE id = %s", (customer_id,))
    c = cursor.fetchone() or {}
    today = today_my()
    cyc = cfg_int(cfg, "ref_cycle_months") or 12
    cs = c.get("ref_cycle_start")
    active = bool(cs) and add_months(parse_date(cs), cyc) > today
    cycle_end = add_months(parse_date(cs), cyc).strftime("%Y-%m-%d") if active else None
    min5 = cfg_float(cfg, "ref_bonus5_min_spend")
    min20 = cfg_float(cfg, "ref_bonus20_min_spend")
    cursor.execute("""
        SELECT r.id, r.status, r.cycle_start, cu.name AS friend_name,
               COALESCE((SELECT SUM(o.total_amount) FROM orders o
                         WHERE o.customer_id = r.referred_id AND o.status = 'NORMAL' AND o.payment_details != %s), 0) AS spend
        FROM referrals r JOIN customers cu ON cu.id = r.referred_id
        WHERE r.referrer_id = %s ORDER BY r.id DESC
    """, (CREDIT_PAY_METHOD, customer_id))
    friends = []
    joined = q5 = q20 = pending = 0
    for r in cursor.fetchall():
        spend = float(r["spend"])
        in_cycle = active and r["status"] == "REWARDED" and r["cycle_start"] == cs
        if r["status"] == "PENDING":
            pending += 1
        if in_cycle:
            joined += 1
            if spend + 0.001 >= min5:
                q5 += 1
            if spend + 0.001 >= min20:
                q20 += 1
        friends.append({"masked": mask_name(r["friend_name"]), "status": r["status"], "spend": spend, "in_cycle": in_cycle})
    return {
        "code": c.get("referral_code"), "cycle_end": cycle_end, "joined": joined, "q5": q5, "q20": q20,
        "pending": pending, "friends": friends,
        "need5": cfg_int(cfg, "ref_bonus5_count"), "need20": cfg_int(cfg, "ref_bonus20_count"),
        "amt5": cfg_float(cfg, "ref_bonus5_amount"), "amt20": cfg_float(cfg, "ref_bonus20_amount"),
        "min5": min5, "min20": min20,
        "reward_amt": cfg_float(cfg, "ref_reward_amount"), "reward_months": cfg_int(cfg, "ref_reward_valid_months"),
        "enabled": cfg.get("ref_enabled") == "1",
    }

def build_referral_note_lines(cfg, link=None):
    """单据底部的推荐说明，非常简短"""
    if cfg.get("ref_enabled") != "1":
        return []
    amt = cfg_float(cfg, "ref_reward_amount")
    if amt <= 0:
        return []
    lines = [f"Refer a friend & earn RM{amt:g} Credit when they make their 1st payment (valid {cfg_int(cfg, 'ref_reward_valid_months')} months)."]
    c5, a5, m5 = cfg_int(cfg, "ref_bonus5_count"), cfg_float(cfg, "ref_bonus5_amount"), cfg_float(cfg, "ref_bonus5_min_spend")
    c20, a20, m20 = cfg_int(cfg, "ref_bonus20_count"), cfg_float(cfg, "ref_bonus20_amount"), cfg_float(cfg, "ref_bonus20_min_spend")
    if c5 > 0 and a5 > 0 and c20 > 0 and a20 > 0:
        if abs(m5 - m20) < 0.001:
            lines.append(f"Bonus: {c5} friends spending RM{m5:g}+ = extra RM{a5:g}; {c20} friends = extra RM{a20:g}.")
        else:
            lines.append(f"Bonus: {c5} friends (RM{m5:g}+ each) = extra RM{a5:g}; {c20} friends (RM{m20:g}+ each) = extra RM{a20:g}.")
    if link:
        lines.append(f"Your link: {link}")
    return lines

def receipt_referral_lines(customer_id, ensure=False):
    """给 WhatsApp 单据 / 网页单据 / PDF 底部用的推荐说明（出错就不显示，不影响单据本身）"""
    try:
        with get_db() as conn:
            with conn.cursor() as cursor:
                cfg = load_ref_settings(cursor)
                if cfg.get("ref_enabled") != "1":
                    return []
                if ensure:
                    code = ensure_referral_code(cursor, customer_id)
                else:
                    cursor.execute("SELECT referral_code FROM customers WHERE id = %s", (customer_id,))
                    row = cursor.fetchone()
                    code = row["referral_code"] if row else None
                conn.commit()
        link = (request.host_url.rstrip('/') + "/r/" + code) if code else None
        return build_referral_note_lines(cfg, link)
    except Exception:
        return []

def count_expiring_customers():
    with get_db() as conn:
        with conn.cursor() as cursor:
            cfg = load_ref_settings(cursor)
            today = today_my()
            limit_str = (today + timedelta(days=cfg_int(cfg, "expiry_alert_days"))).strftime("%Y-%m-%d")
            cursor.execute("""
                SELECT COUNT(DISTINCT customer_id) AS n FROM credit_lots
                WHERE remaining > 0.004 AND expires_at IS NOT NULL AND expires_at >= %s AND expires_at <= %s
                  AND COALESCE(followup_done, FALSE) = FALSE
            """, (today.strftime("%Y-%m-%d"), limit_str))
            return cursor.fetchone()["n"]

def cron_key():
    return hashlib.sha256(("cron:" + ADMIN_PASSWORD).encode()).hexdigest()[:16]

def get_expiring_groups(cursor, cfg):
    """把即将到期的 Credit 按顾客分组"""
    today = today_my()
    today_str = today.strftime("%Y-%m-%d")
    limit_str = (today + timedelta(days=cfg_int(cfg, "expiry_alert_days"))).strftime("%Y-%m-%d")
    cursor.execute("""
        SELECT l.id, l.customer_id, l.remaining, l.kind, l.expires_at, COALESCE(l.followup_done, FALSE) AS followup_done,
               c.name, c.phone
        FROM credit_lots l JOIN customers c ON c.id = l.customer_id
        WHERE l.remaining > 0.004 AND l.expires_at IS NOT NULL AND l.expires_at >= %s AND l.expires_at <= %s
        ORDER BY l.expires_at ASC, l.id ASC
    """, (today_str, limit_str))
    groups = {}
    order = []
    for r in cursor.fetchall():
        g = groups.get(r["customer_id"])
        if not g:
            g = {"customer_id": r["customer_id"], "name": r["name"], "phone": r["phone"], "lots": [], "total": 0.0, "done": True, "days_left": None}
            groups[r["customer_id"]] = g
            order.append(r["customer_id"])
        days_left = (parse_date(r["expires_at"]) - today).days
        g["lots"].append({"remaining": float(r["remaining"]), "kind": LOT_KIND_LABELS.get(r["kind"], r["kind"]), "expires_at": r["expires_at"], "days_left": days_left})
        g["total"] += float(r["remaining"])
        if not r["followup_done"]:
            g["done"] = False
        if g["days_left"] is None or days_left < g["days_left"]:
            g["days_left"] = days_left
    return [groups[k] for k in order]

@app.route("/r/<code>")
def referral_landing(code):
    code = (code or "").strip().upper()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM customers WHERE referral_code = %s", (code,))
            found = cursor.fetchone()
    if found:
        session.permanent = True
        session["ref_code"] = code
        return redirect(url_for("index", ref=code))
    return redirect(url_for("index"))

REFERRALS_PAGE_TEMPLATE = """
    <div class="space-y-6">
        {% if flash %}<div class="p-3 bg-green-50 border border-green-200 text-green-700 rounded-lg text-sm font-bold">✅ {{ flash }}</div>{% endif %}

        <!-- 即将到期 -->
        <div id="expiring" class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
            <h2 class="text-lg font-bold text-gray-900 mb-1">⏰ Credit 即将到期（{{ alert_days }} 天内）</h2>
            <p class="text-xs text-gray-500 mb-4">点「💬 WhatsApp」会打开写好的提醒消息，你确认后直接发给顾客。发完点「✓ 已跟进」，这位顾客就不会再算进首页的提醒数量。</p>
            <div class="space-y-3">
                {% for g in expiring %}
                <div class="border rounded-xl p-4 {% if g.done %}bg-gray-50 opacity-70{% else %}border-amber-200 bg-amber-50{% endif %}">
                    <div class="flex flex-wrap justify-between items-center gap-2">
                        <div>
                            <div class="font-bold text-gray-900">{{ g.name }} <span class="text-gray-400 font-normal text-sm">{{ g.phone }}</span></div>
                            <div class="text-sm text-gray-600 mt-1">
                                {% for l in g.lots %}
                                <div>RM {{ "%.2f"|format(l.remaining) }} · {{ l.kind }} · <b>{{ l.expires_at }}</b> 到期（还剩 {{ l.days_left }} 天）</div>
                                {% endfor %}
                            </div>
                        </div>
                        <div class="flex gap-2 items-center">
                            <a href="/admin/expiring/whatsapp/{{ g.customer_id }}" target="_blank" class="bg-green-600 text-white px-3 py-1.5 rounded-lg text-xs font-bold hover:bg-green-700">💬 WhatsApp</a>
                            {% if g.done %}
                            <a href="/admin/expiring/done/{{ g.customer_id }}?undo=1" class="text-xs text-gray-500 underline font-bold">撤销已跟进</a>
                            {% else %}
                            <a href="/admin/expiring/done/{{ g.customer_id }}" class="bg-white border border-gray-300 text-gray-700 px-3 py-1.5 rounded-lg text-xs font-bold hover:bg-gray-100">✓ 已跟进</a>
                            {% endif %}
                        </div>
                    </div>
                </div>
                {% else %}
                <p class="text-gray-400 text-sm">{{ alert_days }} 天内没有即将到期的 Credit 🎉</p>
                {% endfor %}
            </div>
            <details class="mt-4 text-xs text-gray-500">
                <summary class="cursor-pointer font-semibold text-indigo-600">想每天自动收到 Telegram / 邮件汇总？</summary>
                <p class="mt-2">到 cron-job.org 新建一个每天早上执行的任务，网址填下面这个（配好「设置」页的 Telegram 或邮箱通知后，每天会推送一条即将到期汇总）：</p>
                <code class="block mt-1 p-2 bg-gray-100 rounded break-all">{{ cron_url }}</code>
            </details>
        </div>

        <!-- 推荐设置 -->
        <div class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
            <h2 class="text-lg font-bold text-gray-900 mb-1">⚙️ 推荐奖励与有效期设置</h2>
            <p class="text-xs text-gray-500 mb-4">改了之后只对以后新发的奖励生效，已经发出去的 Credit 保持原来的有效期（可以在会员页单独调整某一张的到期日）。</p>
            <form action="/admin/referrals/settings" method="POST" class="space-y-5">
                <label class="flex items-center gap-2 text-sm font-bold text-gray-800">
                    <input type="checkbox" name="ref_enabled" {% if cfg.ref_enabled == '1' %}checked{% endif %} class="w-4 h-4"> 开启推荐奖励功能
                </label>
                <div>
                    <h3 class="text-sm font-bold text-gray-700 mb-2">每位朋友首单付款后，推荐人得到</h3>
                    <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
                        <div><label class="block text-xs text-gray-500 mb-1">奖励 Credit (RM)</label><input type="number" step="0.01" min="0" name="ref_reward_amount" value="{{ cfg.ref_reward_amount }}" class="w-full border rounded-lg p-2 text-sm"></div>
                        <div><label class="block text-xs text-gray-500 mb-1">有效期（月）</label><input type="number" min="0" name="ref_reward_valid_months" value="{{ cfg.ref_reward_valid_months }}" class="w-full border rounded-lg p-2 text-sm"></div>
                        <div><label class="block text-xs text-gray-500 mb-1">朋友首单最低消费 (RM)</label><input type="number" step="0.01" min="0" name="ref_reward_min_spend" value="{{ cfg.ref_reward_min_spend }}" class="w-full border rounded-lg p-2 text-sm"></div>
                        <div><label class="block text-xs text-gray-500 mb-1">每人每月最多几次（0=不限）</label><input type="number" min="0" name="ref_monthly_cap" value="{{ cfg.ref_monthly_cap }}" class="w-full border rounded-lg p-2 text-sm"></div>
                    </div>
                </div>
                <div>
                    <h3 class="text-sm font-bold text-gray-700 mb-2">里程碑奖励（朋友累计「真钱消费」达到最低消费才算一位）</h3>
                    <div class="grid grid-cols-2 md:grid-cols-5 gap-3 items-end mb-2">
                        <div><label class="block text-xs text-gray-500 mb-1">第一档：满几位</label><input type="number" min="0" name="ref_bonus5_count" value="{{ cfg.ref_bonus5_count }}" class="w-full border rounded-lg p-2 text-sm"></div>
                        <div><label class="block text-xs text-gray-500 mb-1">额外奖励 (RM)</label><input type="number" step="0.01" min="0" name="ref_bonus5_amount" value="{{ cfg.ref_bonus5_amount }}" class="w-full border rounded-lg p-2 text-sm"></div>
                        <div><label class="block text-xs text-gray-500 mb-1">每位朋友最低消费 (RM)</label><input type="number" step="0.01" min="0" name="ref_bonus5_min_spend" value="{{ cfg.ref_bonus5_min_spend }}" class="w-full border rounded-lg p-2 text-sm"></div>
                        <div><label class="block text-xs text-gray-500 mb-1">有效期（月）</label><input type="number" min="0" name="ref_bonus5_valid_months" value="{{ cfg.ref_bonus5_valid_months }}" class="w-full border rounded-lg p-2 text-sm"></div>
                    </div>
                    <div class="grid grid-cols-2 md:grid-cols-5 gap-3 items-end">
                        <div><label class="block text-xs text-gray-500 mb-1">第二档：满几位</label><input type="number" min="0" name="ref_bonus20_count" value="{{ cfg.ref_bonus20_count }}" class="w-full border rounded-lg p-2 text-sm"></div>
                        <div><label class="block text-xs text-gray-500 mb-1">额外奖励 (RM)</label><input type="number" step="0.01" min="0" name="ref_bonus20_amount" value="{{ cfg.ref_bonus20_amount }}" class="w-full border rounded-lg p-2 text-sm"></div>
                        <div><label class="block text-xs text-gray-500 mb-1">每位朋友最低消费 (RM)</label><input type="number" step="0.01" min="0" name="ref_bonus20_min_spend" value="{{ cfg.ref_bonus20_min_spend }}" class="w-full border rounded-lg p-2 text-sm"></div>
                        <div><label class="block text-xs text-gray-500 mb-1">有效期（月）</label><input type="number" min="0" name="ref_bonus20_valid_months" value="{{ cfg.ref_bonus20_valid_months }}" class="w-full border rounded-lg p-2 text-sm"></div>
                    </div>
                </div>
                <div class="grid grid-cols-2 md:grid-cols-4 gap-3">
                    <div><label class="block text-xs text-gray-500 mb-1">里程碑周期（月）：从第一位有效推荐开始算，满了自动刷新</label><input type="number" min="1" name="ref_cycle_months" value="{{ cfg.ref_cycle_months }}" class="w-full border rounded-lg p-2 text-sm"></div>
                    <div><label class="block text-xs text-gray-500 mb-1">到期前几天提醒我</label><input type="number" min="1" name="expiry_alert_days" value="{{ cfg.expiry_alert_days }}" class="w-full border rounded-lg p-2 text-sm"></div>
                    <div><label class="block text-xs text-gray-500 mb-1">顾客充值 Credit 默认有效期（月，0=不过期）</label><input type="number" min="0" name="topup_valid_months" value="{{ cfg.topup_valid_months }}" class="w-full border rounded-lg p-2 text-sm"></div>
                </div>
                <button class="bg-indigo-600 text-white px-5 py-2 rounded-lg font-bold text-sm hover:bg-indigo-700">保存设置</button>
            </form>
        </div>

        <!-- 推荐记录 -->
        <div class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
            <div class="flex flex-wrap justify-between items-center gap-2 mb-3">
                <h2 class="text-lg font-bold text-gray-900">🤝 推荐记录</h2>
                <div class="text-xs text-gray-500">已奖励 {{ stats.rewarded }} · 等首单付款 {{ stats.pending }} · 本月发出奖励 RM {{ "%.2f"|format(stats.month_cost) }} · 赠送 Credit 累计已被使用 RM {{ "%.2f"|format(stats.used_total) }}</div>
            </div>
            <div class="overflow-x-auto">
                <table class="w-full text-left text-sm border-collapse">
                    <thead><tr class="border-b bg-gray-50 text-xs text-gray-400"><th class="p-2">时间</th><th class="p-2">推荐人</th><th class="p-2">朋友</th><th class="p-2">状态</th><th class="p-2">备注</th><th class="p-2">操作</th></tr></thead>
                    <tbody>
                        {% for r in referrals %}
                        <tr class="border-b">
                            <td class="p-2 text-xs text-gray-500">{{ r.created_at }}</td>
                            <td class="p-2"><a href="/admin/customers?id={{ r.referrer_id }}" class="font-semibold text-indigo-600 hover:underline">{{ r.referrer_name }}</a><div class="text-[11px] text-gray-400">{{ r.referrer_phone }}</div></td>
                            <td class="p-2"><a href="/admin/customers?id={{ r.referred_id }}" class="font-semibold text-indigo-600 hover:underline">{{ r.friend_name }}</a><div class="text-[11px] text-gray-400">{{ r.friend_phone }}</div></td>
                            <td class="p-2">
                                {% if r.status == 'REWARDED' %}<span class="bg-green-100 text-green-700 px-2 py-0.5 rounded-full text-xs font-bold">已奖励</span>
                                {% elif r.status == 'PENDING' %}<span class="bg-amber-100 text-amber-700 px-2 py-0.5 rounded-full text-xs font-bold">等首单付款</span>
                                {% else %}<span class="bg-red-100 text-red-600 px-2 py-0.5 rounded-full text-xs font-bold">已拒绝</span>{% endif %}
                            </td>
                            <td class="p-2 text-xs text-gray-500">{{ r.note or '' }}</td>
                            <td class="p-2">{% if r.status != 'REJECTED' %}<a href="/admin/referrals/reject/{{ r.id }}" onclick="return confirm('确定拒绝这笔推荐吗？还没用掉的奖励 Credit 会被收回。')" class="text-red-500 text-xs font-bold">拒绝</a>{% endif %}</td>
                        </tr>
                        {% else %}
                        <tr><td colspan="6" class="p-4 text-gray-400">还没有推荐记录</td></tr>
                        {% endfor %}
                    </tbody>
                </table>
            </div>
        </div>
    </div>
"""

@app.route("/admin/referrals")
@admin_required
def admin_referrals():
    sweep_and_commit()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cfg = load_ref_settings(cursor)
            expiring = get_expiring_groups(cursor, cfg)
            cursor.execute("""
                SELECT r.*, a.name AS referrer_name, a.phone AS referrer_phone, b.name AS friend_name, b.phone AS friend_phone
                FROM referrals r JOIN customers a ON a.id = r.referrer_id JOIN customers b ON b.id = r.referred_id
                ORDER BY r.id DESC LIMIT 100
            """)
            referrals = cursor.fetchall()
            cursor.execute("SELECT COUNT(*) FILTER (WHERE status = 'REWARDED') AS rewarded, COUNT(*) FILTER (WHERE status = 'PENDING') AS pending FROM referrals")
            s = cursor.fetchone()
            cursor.execute("""
                SELECT COALESCE(SUM(amount), 0) AS n FROM credit_lots
                WHERE kind IN ('R20', 'B5', 'B20') AND created_at LIKE %s
            """, (today_my().strftime("%Y-%m") + "%",))
            month_cost = float(cursor.fetchone()["n"])
            cursor.execute("""
                SELECT COALESCE(SUM(u.amount), 0) AS n FROM credit_lot_usage u
                JOIN credit_lots l ON l.id = u.lot_id JOIN orders o ON o.id = u.order_id
                WHERE o.status = 'NORMAL' AND l.kind IN ('R20', 'B5', 'B20', 'gift')
            """)
            used_total = float(cursor.fetchone()["n"])
    stats = {"rewarded": s["rewarded"], "pending": s["pending"], "month_cost": month_cost, "used_total": used_total}
    cron_url = request.host_url.rstrip('/') + "/cron/expiry-digest/" + cron_key()
    return render_template_string(
        LAYOUT_TEMPLATE.replace("{% block content %}{% endblock %}", REFERRALS_PAGE_TEMPLATE),
        cfg=cfg, expiring=expiring, referrals=referrals, stats=stats, alert_days=cfg_int(cfg, "expiry_alert_days"),
        cron_url=cron_url, flash=request.args.get("ok")
    )

@app.route("/admin/referrals/settings", methods=["POST"])
@admin_required
def admin_referrals_settings():
    with get_db() as conn:
        with conn.cursor() as cursor:
            for key, default in REF_DEFAULTS.items():
                if key == "ref_enabled":
                    val = "1" if request.form.get("ref_enabled") else "0"
                else:
                    raw = (request.form.get(key) or "").strip()
                    try:
                        num = float(raw)
                        if num < 0:
                            raise ValueError
                        val = raw
                    except ValueError:
                        val = default
                cursor.execute(
                    "INSERT INTO settings (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
                    (key, val)
                )
            conn.commit()
    return redirect(url_for("admin_referrals", ok="设置已保存"))

@app.route("/admin/referrals/reject/<int:id>")
@admin_required
def admin_referrals_reject(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            revoke_referral(cursor, id, "后台手动拒绝")
            conn.commit()
    return redirect(url_for("admin_referrals", ok="已拒绝这笔推荐"))

@app.route("/admin/expiring/whatsapp/<int:cid>")
@admin_required
def admin_expiring_whatsapp(cid):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cfg = load_ref_settings(cursor)
            groups = [g for g in get_expiring_groups(cursor, cfg) if g["customer_id"] == cid]
    if not groups:
        return redirect(url_for("admin_referrals", ok="这位顾客现在没有即将到期的 Credit"))
    g = groups[0]
    lines = "\n".join(f"• RM {l['remaining']:.2f} — expires on {l['expires_at']}" for l in g["lots"])
    portal_hint = request.host_url.rstrip('/') + "/"
    msg = (
        f"Hi {g['name']} 😊\n\n"
        f"A friendly reminder from Dew Hair Salon 💇 You still have Credit that will expire soon:\n\n"
        f"{lines}\n\n"
        f"Book your next visit and use it before it expires: {portal_hint}\n\n"
        f"We'd love to see you again! 💚"
    )
    phone = "".join(filter(str.isdigit, g["phone"]))
    if phone.startswith('0'):
        phone = '6' + phone
    return redirect(f"https://api.whatsapp.com/send?phone={phone}&text={urllib.parse.quote(msg)}")

@app.route("/admin/expiring/done/<int:cid>")
@admin_required
def admin_expiring_done(cid):
    undo = request.args.get("undo") == "1"
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                "UPDATE credit_lots SET followup_done = %s WHERE customer_id = %s AND remaining > 0.004 AND expires_at IS NOT NULL",
                (not undo, cid)
            )
            conn.commit()
    return redirect(url_for("admin_referrals") + "#expiring")

@app.route("/cron/expiry-digest/<key>")
def cron_expiry_digest(key):
    """给 cron-job.org 每天访问一次：把即将到期的 Credit 汇总推送到你的 Telegram / 邮箱，同时也能让网站保持唤醒"""
    if not hmac.compare_digest(key, cron_key()):
        return "forbidden", 403
    sweep_and_commit()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cfg = load_ref_settings(cursor)
            groups = [g for g in get_expiring_groups(cursor, cfg) if not g["done"]]
    if not groups:
        return "ok - nothing expiring", 200
    lines = [f"⏰ {len(groups)} customer(s) have Credit expiring within {cfg_int(cfg, 'expiry_alert_days')} days:"]
    for g in groups[:30]:
        lines.append(f"• {g['name']} ({g['phone']}) — RM {g['total']:.2f}, earliest in {g['days_left']} day(s)")
    lines.append("\nFollow up: " + request.host_url.rstrip('/') + "/admin/referrals")
    msg = "\n".join(lines)
    sent = send_telegram_notification(msg)
    sent_mail = send_email_notification("⏰ Dew Hair Salon - Credit expiring soon", msg)
    return f"ok - {len(groups)} customers, telegram={sent}, email={sent_mail}", 200

@app.route("/admin/lot/update/<int:lot_id>", methods=["POST"])
@admin_required
def admin_lot_update(lot_id):
    exp = (request.form.get("expires_at") or "").strip()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT customer_id FROM credit_lots WHERE id = %s", (lot_id,))
            row = cursor.fetchone()
            if not row:
                return redirect(url_for("admin_customers"))
            cid = row["customer_id"]
            if exp:
                try:
                    parse_date(exp)
                except ValueError:
                    return redirect(url_for("admin_customers", id=cid, error="日期格式不对"))
            cursor.execute("UPDATE credit_lots SET expires_at = %s, followup_done = FALSE WHERE id = %s", (exp or None, lot_id))
            conn.commit()
    return redirect(url_for("admin_customers", id=cid, success="有效期已更新（留空 = 不过期）"))

@app.route("/admin/customer/base-valid/<int:id>", methods=["POST"])
@admin_required
def admin_customer_base_valid(id):
    """给顾客原本不过期的储值 Credit 设置有效期：把这部分变成一张有到期日的券"""
    exp = (request.form.get("expires_at") or "").strip()
    try:
        exp_date = parse_date(exp)
    except ValueError:
        return redirect(url_for("admin_customers", id=id, error="请选择有效期日期"))
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT COALESCE(credits, 0) AS credits FROM customers WHERE id = %s", (id,))
            row = cursor.fetchone()
            if not row:
                return redirect(url_for("admin_customers"))
            cursor.execute("SELECT COALESCE(SUM(remaining), 0) AS n FROM credit_lots WHERE customer_id = %s AND remaining > 0.004", (id,))
            base = max(0.0, round(float(row["credits"]) - float(cursor.fetchone()["n"]), 2))
            try:
                amount = round(float(request.form.get("amount") or base), 2)
            except ValueError:
                amount = base
            amount = min(amount, base)
            if amount <= 0:
                return redirect(url_for("admin_customers", id=id, error="没有可以设置有效期的储值 Credit"))
            cursor.execute("""
                INSERT INTO credit_lots (customer_id, amount, remaining, kind, reason, created_at, expires_at)
                VALUES (%s, %s, %s, 'topup', %s, %s, %s)
            """, (id, amount, amount, "Top-up credit (validity set by admin)", get_current_time(), exp_date.strftime("%Y-%m-%d")))
            conn.commit()
    return redirect(url_for("admin_customers", id=id, success=f"已把 RM {amount:.2f} 储值 Credit 的有效期设为 {exp}"))

@app.route("/admin/customer/referrer/<int:id>", methods=["POST"])
@admin_required
def admin_customer_set_referrer(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            ok, msg = link_referral(cursor, id, request.form.get("referrer_input"))
            conn.commit()
    if ok:
        return redirect(url_for("admin_customers", id=id, success=msg))
    return redirect(url_for("admin_customers", id=id, error=msg))


CREDIT_PAY_METHOD = "Credit Balance Deduct"

def pay_bucket_key(payment):
    """把支付方式归类。Credit Balance Deduct 是用储值余额抵扣，钱在顾客充值那一单已经收过了，所以要和现金/刷卡/TNG 分开算"""
    if payment == CREDIT_PAY_METHOD:
        return "credit"
    if payment == "Cash":
        return "cash"
    if payment == "Credit Card":
        return "card"
    if payment == "TNG / QRPay":
        return "tng"
    return "other"

def empty_pay_bucket():
    return {"cash": 0.0, "card": 0.0, "tng": 0.0, "other": 0.0, "credit": 0.0, "received": 0.0}

def finalize_pay_bucket(b):
    b["received"] = round(b["cash"] + b["card"] + b["tng"] + b["other"], 2)
    return b

@app.route("/admin/orders")
@admin_required
def admin_orders():
    search_q = request.args.get("q", "").strip()
    date_q = request.args.get("date", "").strip()
    
    with get_db() as conn:
        with conn.cursor() as cursor:
            query = """
                SELECT o.*, c.name as customer_name, c.phone as customer_phone, c.token as customer_token 
                FROM orders o 
                JOIN customers c ON o.customer_id = c.id 
                WHERE 1=1
            """
            params = []
            if search_q:
                query += " AND (o.order_no ILIKE %s OR c.name ILIKE %s OR c.phone ILIKE %s)"
                params.extend([f"%{search_q}%", f"%{search_q}%", f"%{search_q}%"])
            if date_q:
                query += " AND o.created_at LIKE %s"
                params.append(f"{date_q}%")
                
            query += " ORDER BY o.created_at DESC"
            cursor.execute(query, params)
            orders = cursor.fetchall()

            today_str = get_current_date()
            month_prefix = today_str[:7]
            summary_sql = """
                SELECT COALESCE(SUM(CASE WHEN payment_details = 'Credit Balance Deduct' THEN 0 ELSE total_amount END), 0) as received,
                       COALESCE(SUM(CASE WHEN payment_details = 'Credit Balance Deduct' THEN total_amount ELSE 0 END), 0) as credit_used,
                       COUNT(*) as cnt
                FROM orders WHERE status = 'NORMAL' AND created_at LIKE %s
            """
            cursor.execute(summary_sql, (f"{today_str}%",))
            today_summary = cursor.fetchone()
            cursor.execute(summary_sql, (f"{month_prefix}%",))
            month_summary = cursor.fetchone()

        filtered_pay = empty_pay_bucket()
        filtered_count = 0

        # 按月份分组，月份里再按天分组（orders 已经按时间倒序排列，顺序分组即可保持从新到旧）
        # 每个分组都把「实收（现金/刷卡/TNG）」和「Credit 扣款」分开统计，不用再一笔笔自己算
        order_month_groups = []
        om_lookup = {}
        od_lookup = {}
        for o in orders:
            month_key = o["created_at"][:7]
            day_key = o["created_at"][:10]
            if month_key not in om_lookup:
                group = {"month": month_key, "days": [], "pay": empty_pay_bucket(), "count": 0}
                om_lookup[month_key] = group
                order_month_groups.append(group)
            g = om_lookup[month_key]
            if day_key not in od_lookup:
                day_group = {"day": day_key, "orders": [], "pay": empty_pay_bucket(), "count": 0}
                od_lookup[day_key] = day_group
                g["days"].append(day_group)
            dg = od_lookup[day_key]
            dg["orders"].append(o)
            if o["status"] == "NORMAL":
                key = pay_bucket_key(o["payment_details"])
                amt = o["total_amount"]
                dg["pay"][key] += amt
                g["pay"][key] += amt
                filtered_pay[key] += amt
                dg["count"] += 1
                g["count"] += 1
                filtered_count += 1
        for g in order_month_groups:
            finalize_pay_bucket(g["pay"])
            for dg in g["days"]:
                finalize_pay_bucket(dg["pay"])
        finalize_pay_bucket(filtered_pay)
        
    return render_template_string(LAYOUT_TEMPLATE.replace("{% block content %}{% endblock %}", """
        <div class="grid grid-cols-1 sm:grid-cols-3 gap-4 mb-4">
            <div class="bg-white rounded-2xl shadow-sm border border-gray-100 p-5">
                <div class="text-xs font-semibold text-gray-400 mb-1">今天实收（现金 / 刷卡 / TNG）</div>
                <div class="text-2xl font-extrabold text-gray-900">RM {{ "%.2f"|format(today_summary.received) }}</div>
                <div class="text-xs font-bold text-purple-600 mt-1">💎 Credit 扣款 RM {{ "%.2f"|format(today_summary.credit_used) }}（另计，不是新收入）</div>
                <div class="text-xs text-gray-400 mt-1">{{ today_summary.cnt }} 笔订单</div>
            </div>
            <div class="bg-white rounded-2xl shadow-sm border border-gray-100 p-5">
                <div class="text-xs font-semibold text-gray-400 mb-1">本月实收（现金 / 刷卡 / TNG）</div>
                <div class="text-2xl font-extrabold text-gray-900">RM {{ "%.2f"|format(month_summary.received) }}</div>
                <div class="text-xs font-bold text-purple-600 mt-1">💎 Credit 扣款 RM {{ "%.2f"|format(month_summary.credit_used) }}（另计，不是新收入）</div>
                <div class="text-xs text-gray-400 mt-1">{{ month_summary.cnt }} 笔订单</div>
            </div>
            <div class="bg-indigo-50 rounded-2xl border border-indigo-100 p-5">
                <div class="text-xs font-semibold text-indigo-400 mb-1">当前筛选结果 实收合计</div>
                <div class="text-2xl font-extrabold text-indigo-700">RM {{ "%.2f"|format(filtered_pay.received) }}</div>
                <div class="text-xs text-indigo-500 mt-1">现金 {{ "%.2f"|format(filtered_pay.cash) }} · 刷卡 {{ "%.2f"|format(filtered_pay.card) }} · TNG {{ "%.2f"|format(filtered_pay.tng) }}{% if filtered_pay.other > 0 %} · 其他 {{ "%.2f"|format(filtered_pay.other) }}{% endif %}</div>
                <div class="text-xs font-bold text-purple-600 mt-1">💎 Credit 扣款 RM {{ "%.2f"|format(filtered_pay.credit) }}（另计）</div>
                <div class="text-xs text-indigo-400 mt-1">{{ filtered_count }} 笔订单（不含已作废）</div>
            </div>
        </div>

        <div class="bg-white p-6 rounded shadow space-y-4">
            <div class="flex flex-col md:flex-row justify-between items-start md:items-center gap-4">
                <h2 class="text-xl font-bold">历史订单管理与单据查询</h2>
                <form action="/admin/orders" method="GET" class="flex flex-wrap gap-2 items-center w-full md:w-auto">
                    <input type="date" name="date" value="{{ date_q }}" class="border rounded px-3 py-1 text-sm">
                    <input type="text" name="q" value="{{ search_q }}" placeholder="搜单号、姓名、电话..." class="border rounded px-3 py-1 text-sm flex-grow">
                    <button class="bg-indigo-600 text-white px-3 py-1 rounded text-sm font-bold">筛选/查询</button>
                    {% if search_q or date_q %}
                    <a href="/admin/orders" class="bg-gray-300 text-gray-700 px-3 py-1 rounded text-sm font-bold">重置</a>
                    {% endif %}
                </form>
            </div>
            
            {% for g in order_month_groups %}
            <details class="border border-gray-100 rounded-xl overflow-hidden" {% if loop.first %}open{% endif %}>
                <summary class="cursor-pointer bg-gray-50 px-4 py-3 flex flex-wrap justify-between items-center gap-2 font-bold text-gray-800 hover:bg-gray-100">
                    <span>{{ g.month }}</span>
                    <span class="text-sm font-normal text-gray-500">{{ g.count }} 笔 · 实收 <span class="text-green-600 font-bold">RM {{ "%.2f"|format(g.pay.received) }}</span> · <span class="text-purple-600 font-bold">💎 Credit 扣款 RM {{ "%.2f"|format(g.pay.credit) }}</span></span>
                </summary>
                <table class="w-full text-left border-collapse">
                    <thead>
                        <tr class="border-b bg-gray-50 text-xs text-gray-400">
                            <th class="p-2">单号</th>
                            <th class="p-2">时间</th>
                            <th class="p-2">顾客姓名与电话</th>
                            <th class="p-2">金额 (RM)</th>
                            <th class="p-2">支付/状态</th>
                            <th class="p-2">备注</th>
                            <th class="p-2">操作</th>
                        </tr>
                    </thead>
                    <tbody>
                        {% for dg in g.days %}
                        <tr class="bg-indigo-50">
                            <td colspan="7" class="px-2 py-1.5 text-xs font-bold text-indigo-700">
                                📅 {{ dg.day }} — {{ dg.count }} 笔 · 实收 RM {{ "%.2f"|format(dg.pay.received) }}
                                <span class="font-normal text-indigo-500">（现金 {{ "%.2f"|format(dg.pay.cash) }} · 刷卡 {{ "%.2f"|format(dg.pay.card) }} · TNG {{ "%.2f"|format(dg.pay.tng) }}{% if dg.pay.other > 0 %} · 其他 {{ "%.2f"|format(dg.pay.other) }}{% endif %}）</span>
                                · <span class="text-purple-600">💎 Credit 扣款 RM {{ "%.2f"|format(dg.pay.credit) }}</span>
                            </td>
                        </tr>
                        {% for order in dg.orders %}
                        <tr class="border-b {% if order.status == 'VOID' %}bg-red-50 text-gray-400 line-through{% endif %}">
                            <td class="p-2 font-bold text-indigo-600">
                                <a href="/admin/order/invoice/{{ order.id }}" class="underline hover:text-indigo-800">{{ order.order_no }}</a>
                            </td>
                            <td class="p-2">{{ order.created_at }}</td>
                            <td class="p-2">{{ order.customer_name }} ({{ order.customer_phone }})</td>
                            <td class="p-2 font-bold {% if order.status != 'VOID' and order.payment_details == 'Credit Balance Deduct' %}text-purple-600{% endif %}">RM {{ "%.2f"|format(order.total_amount) }}</td>
                            <td class="p-2 font-bold">
                                {% if order.status == 'VOID' %}<span class="text-red-600">【已作废】</span>
                                {% elif order.payment_details == 'Credit Balance Deduct' %}<span class="bg-purple-100 text-purple-700 px-2 py-0.5 rounded-full text-xs">💎 Credit 扣款</span>
                                {% else %}{{ order.payment_details }}{% endif %}
                            </td>
                            <td class="p-2">
                                <form action="/admin/order/remark/{{ order.id }}" method="POST" class="flex gap-1 items-center">
                                    <input type="text" name="remark" value="{{ order.remark or '' }}" placeholder="备注..." class="border rounded px-2 py-1 text-xs w-32">
                                    <button class="bg-gray-200 hover:bg-gray-300 text-gray-700 px-2 py-1 rounded text-xs font-bold">保存</button>
                                </form>
                            </td>
                            <td class="p-2 flex gap-2 items-center text-sm">
                                <a href="/admin/order/invoice/{{ order.id }}" class="text-indigo-600 font-bold hover:underline">查看/下载</a>
                                <a href="/admin/order/whatsapp/{{ order.id }}" target="_blank" class="bg-green-600 text-white px-2.5 py-1 rounded font-bold hover:bg-green-700 text-xs flex items-center gap-1">
                                    💬 WhatsApp
                                </a>
                                {% if order.status != 'VOID' %}
                                <a href="/admin/order/void/{{ order.id }}" onclick="return confirm('确定作废此订单吗？')" class="text-red-500 font-bold">作废</a>
                                {% endif %}
                            </td>
                        </tr>
                        {% endfor %}
                        {% endfor %}
                    </tbody>
                </table>
            </details>
            {% else %}
            <p class="p-6 text-center text-gray-400">没有找到相关历史订单</p>
            {% endfor %}
        </div>
    """), orders=orders, search_q=search_q, date_q=date_q, today_summary=today_summary, month_summary=month_summary, filtered_pay=filtered_pay, filtered_count=filtered_count, order_month_groups=order_month_groups)

@app.route("/admin/order/remark/<int:id>", methods=["POST"])
@admin_required
def update_order_remark(id):
    remark = request.form.get("remark", "")
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE orders SET remark = %s WHERE id = %s", (remark, id))
            conn.commit()
    return redirect(url_for("admin_orders"))

def prepare_receipt_data(order, items):
    """给单据算好每个项目的原价/折扣/加减价，以及汇总数字。旧订单没有原价记录，就当作没折扣。
    折扣(discount)：用折扣功能打的折；调价(adjust)：收银时直接改了这个项目的收费（比原价低如 Deposit，或比原价高）"""
    items_original = 0.0
    items_after = 0.0
    discount_total = 0.0
    adjust_total = 0.0
    for it in items:
        price = float(it["price"])
        orig = it.get("original_price")
        orig = float(orig) if orig is not None else price
        diff = round(orig - price, 2)  # 正数=比原价少收，负数=比原价多收
        adjusted = bool(it.get("price_adjusted"))
        it["orig_display"] = orig
        it["disc_display"] = diff
        it["adjusted"] = adjusted
        it["note_display"] = (it.get("item_note") or "").strip()
        items_original += orig
        items_after += price
        if adjusted:
            adjust_total += diff
        else:
            discount_total += diff
    order_disc = float(order.get("discount_amount") or 0)
    adjustment = round(float(order["total_amount"]) - (items_after - order_disc), 2)
    return {
        "items_original": round(items_original, 2),
        "items_discount": round(discount_total, 2),
        "items_adjust": round(adjust_total, 2),
        "order_discount": order_disc,
        "adjustment": adjustment if abs(adjustment) >= 0.01 else 0.0,  # 实收金额手动改过时的差额
    }

def build_receipt_pdf(order, items):
    """用 reportlab 生成 PDF 收据：每项原价/折扣或调价/最终价，汇总，Remark 放最底（不含员工佣金，只显示员工名字）"""
    from reportlab.lib.pagesizes import A4
    from reportlab.lib import colors
    from reportlab.lib.units import mm
    from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from xml.sax.saxutils import escape

    summary = prepare_receipt_data(order, items)
    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, topMargin=20*mm, bottomMargin=20*mm, leftMargin=20*mm, rightMargin=20*mm)
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle('title', parent=styles['Heading1'], textColor=colors.HexColor('#4f46e5'))
    normal = styles['Normal']

    elements = [
        Paragraph("Dew Hair Salon", title_style),
        Paragraph("Official Receipt", normal),
        Spacer(1, 10),
        Paragraph(f"<b>Order No:</b> {order['order_no']}", normal),
        Paragraph(f"<b>Date/Time:</b> {order['created_at']}", normal),
        Paragraph(f"<b>Customer:</b> {escape(order['customer_name'])} ({order['customer_phone']})", normal),
        Paragraph(f"<b>Payment Method:</b> {order['payment_details']}", normal),
        Paragraph(f"<b>Credit Balance:</b> RM {order.get('customer_credits', 0.0):.2f}", normal),
        Spacer(1, 14),
    ]

    table_data = [["Item", "Staff", "Original", "Disc. / Adj.", "Price"]]
    for item in items:
        staff_names = ", ".join(c["staff_name"] for c in item.get("collaborators", [])) or (item.get("staff_name") or "-")
        diff = item["disc_display"]
        if abs(diff) < 0.005:
            diff_txt = "-"
        elif item["adjusted"]:
            diff_txt = f"Adj -{diff:.2f}" if diff > 0 else f"Adj +{abs(diff):.2f}"
        else:
            diff_txt = f"-{diff:.2f}"
        name_txt = item["item_name"] + (f"\n({item['note_display']})" if item["note_display"] else "")
        table_data.append([
            name_txt, staff_names,
            f"{item['orig_display']:.2f}",
            diff_txt,
            f"{item['price']:.2f}",
        ])
    tbl = Table(table_data, colWidths=[55*mm, 38*mm, 24*mm, 28*mm, 25*mm])
    tbl.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f3f4f6')),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('LINEBELOW', (0, 0), (-1, -1), 0.25, colors.lightgrey),
        ('ALIGN', (2, 0), (-1, -1), 'RIGHT'),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('TEXTCOLOR', (3, 1), (3, -1), colors.HexColor('#dc2626')),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
    ]))
    elements.append(tbl)
    elements.append(Spacer(1, 10))

    rows = [["Original Total", f"RM {summary['items_original']:.2f}"]]
    if summary["items_discount"] > 0:
        rows.append(["Item Discounts", f"- RM {summary['items_discount']:.2f}"])
    if abs(summary["items_adjust"]) >= 0.01:
        sign = "-" if summary["items_adjust"] > 0 else "+"
        rows.append(["Price Adjustments", f"{sign} RM {abs(summary['items_adjust']):.2f}"])
    if summary["order_discount"] > 0:
        label = "Order Discount"
        if (order.get("discount_type") or "percent") != "fixed":
            label += f" ({(order.get('discount_percent') or 0):.1f}%)"
        rows.append([label, f"- RM {summary['order_discount']:.2f}"])
    if summary["adjustment"]:
        sign = "+" if summary["adjustment"] > 0 else "-"
        rows.append(["Adjustment", f"{sign} RM {abs(summary['adjustment']):.2f}"])
    rows.append(["Total", f"RM {order['total_amount']:.2f}"])
    sum_tbl = Table(rows, colWidths=[120*mm, 50*mm])
    sum_tbl.setStyle(TableStyle([
        ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
        ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, -1), (-1, -1), 12),
        ('LINEABOVE', (0, -1), (-1, -1), 0.8, colors.black),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(sum_tbl)

    # Remark 放在最底部，单独一个框，不挤在顶部信息里
    if order.get('remark'):
        elements.append(Spacer(1, 18))
        remark_tbl = Table([[Paragraph(f"<b>Remark:</b> {escape(order['remark'])}", normal)]], colWidths=[170*mm])
        remark_tbl.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#fffbeb')),
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#fde68a')),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('TOPPADDING', (0, 0), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ]))
        elements.append(remark_tbl)

    elements.append(Spacer(1, 20))
    elements.append(Paragraph("Thank you for visiting us! Hope to see you again soon.", normal))
    note_lines = receipt_referral_lines(order["customer_id"], ensure=False)
    if note_lines:
        small = ParagraphStyle('refnote', parent=normal, fontSize=8, textColor=colors.HexColor('#6b7280'), leading=11)
        elements.append(Spacer(1, 12))
        for ln in note_lines:
            elements.append(Paragraph(escape(ln), small))

    doc.build(elements)
    buf.seek(0)
    return buf

@app.route("/receipt/<token>/<int:order_id>")
def customer_receipt_pdf(token, order_id):
    """顾客专属的 PDF 收据下载链接，不需要登录后台，但要 token 与订单顾客匹配才给看"""
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT o.*, c.name as customer_name, c.phone as customer_phone, c.token as customer_token, c.credits as customer_credits
                FROM orders o JOIN customers c ON o.customer_id = c.id
                WHERE o.id = %s AND c.token = %s
            """, (order_id, token))
            order = cursor.fetchone()
            if not order:
                return "Receipt not found", 404
            cursor.execute("SELECT * FROM order_items WHERE order_id = %s", (order_id,))
            items = cursor.fetchall()
            for item in items:
                cursor.execute("SELECT staff_name FROM order_item_staff WHERE order_item_id = %s", (item["id"],))
                item["collaborators"] = cursor.fetchall()

    try:
        pdf_buf = build_receipt_pdf(order, items)
    except ImportError:
        return "生成 PDF 需要先在 requirements.txt 里加上 reportlab 这个库，重新部署后再试一次。", 500

    return send_file(pdf_buf, mimetype="application/pdf", as_attachment=False, download_name=f"receipt_{order['order_no']}.pdf")

@app.route("/admin/order/whatsapp/<int:id>")
@admin_required
def admin_order_whatsapp(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT o.*, c.name as customer_name, c.phone as customer_phone, c.token as customer_token, c.credits as customer_credits
                FROM orders o JOIN customers c ON o.customer_id = c.id WHERE o.id = %s
            """, (id,))
            order = cursor.fetchone()
            if not order:
                return "Order not found", 404
            cursor.execute("SELECT * FROM order_items WHERE order_id = %s", (id,))
            items = cursor.fetchall()

    summary = prepare_receipt_data(order, items)
    lines = []
    for item in items:
        name = item['item_name'] + (f" ({item['note_display']})" if item["note_display"] else "")
        diff = item["disc_display"]
        if abs(diff) < 0.005:
            lines.append(f"- {name}: RM {item['price']:.2f}")
        elif item["adjusted"]:
            lines.append(f"- {name}: RM {item['price']:.2f} (item price RM {item['orig_display']:.2f})")
        else:
            lines.append(f"- {name}: RM {item['orig_display']:.2f} → RM {item['price']:.2f} (-RM {diff:.2f})")
    items_str = "\n".join(lines)

    sum_str = f"Original Total: RM {summary['items_original']:.2f}\n"
    if summary["items_discount"] > 0:
        sum_str += f"Item Discounts: -RM {summary['items_discount']:.2f}\n"
    if abs(summary["items_adjust"]) >= 0.01:
        sum_str += f"Price Adjustments: {'-' if summary['items_adjust'] > 0 else '+'}RM {abs(summary['items_adjust']):.2f}\n"
    if summary["order_discount"] > 0:
        sum_str += f"Order Discount: -RM {summary['order_discount']:.2f}\n"
    if summary["adjustment"]:
        sum_str += f"Adjustment: {'+' if summary['adjustment'] > 0 else '-'}RM {abs(summary['adjustment']):.2f}\n"

    receipt_link = request.host_url.rstrip('/') + f"/receipt/{order['customer_token']}/{order['id']}"
    msg = (
        f"🌟 *Dew Hair Salon - Official Invoice* 🌟\n\n"
        f"Hello *{order['customer_name']}*,\n"
        f"Thank you for visiting us! Here's your receipt:\n\n"
        f"🧾 *Order No:* {order['order_no']}\n"
        f"📅 *Date:* {order['created_at']}\n"
        f"💳 *Payment:* {order['payment_details']}\n\n"
        f"*Purchased Items:*\n{items_str}\n\n"
        f"{sum_str}"
        f"💰 *Total Amount:* RM {order['total_amount']:.2f}\n"
        f"💎 *Credit Balance:* RM {order['customer_credits']:.2f}\n"
    )
    if order['remark']:
        msg += f"\n📝 *Remark:* {order['remark']}\n"

    msg += f"\n📄 *Download your PDF Receipt here:*\n{receipt_link}\n\nHope to see you again soon!"
    note_lines = receipt_referral_lines(order["customer_id"], ensure=(order["status"] == "NORMAL"))
    if note_lines:
        msg += "\n\n🎁 " + "\n".join(note_lines)

    phone = "".join(filter(str.isdigit, order['customer_phone']))
    if phone.startswith('0'):
        phone = '6' + phone

    wa_url = f"https://api.whatsapp.com/send?phone={phone}&text={urllib.parse.quote(msg)}"
    return redirect(wa_url)

@app.route("/admin/order/invoice/<int:id>")
@admin_required
def admin_order_invoice(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT o.*, c.name as customer_name, c.phone as customer_phone, c.token as customer_token, c.credits as customer_credits
                FROM orders o JOIN customers c ON o.customer_id = c.id WHERE o.id = %s
            """, (id,))
            order = cursor.fetchone()
            if not order: return "Order not found", 404
            cursor.execute("SELECT * FROM order_items WHERE order_id = %s", (id,))
            items = cursor.fetchall()
            for item in items:
                cursor.execute("SELECT staff_name, commission_amount FROM order_item_staff WHERE order_item_id = %s", (item["id"],))
                item["collaborators"] = cursor.fetchall()
    summary = prepare_receipt_data(order, items)
    note_lines = receipt_referral_lines(order["customer_id"], ensure=(order["status"] == "NORMAL"))

    return render_template_string("""
        <div style="max-width:600px;margin:40px auto;padding:28px;border:1px solid #ccc;font-family:sans-serif;border-radius:8px;background:#fff;box-shadow:0 2px 8px rgba(0,0,0,0.1);">
            <div style="display:flex;justify-content:space-between;align-items:center;border-bottom:2px solid #4f46e5;padding-bottom:10px;margin-bottom:16px;">
                <h2 style="color:#4f46e5;margin:0;">Dew Hair Salon - Invoice</h2>
                <span style="font-size:14px;font-weight:bold;color:{% if order.status == 'VOID' %}red{% else %}green{% endif %};">{{ order.status }}</span>
            </div>

            <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px 20px;font-size:13px;margin-bottom:22px;">
                <div><div style="color:#9ca3af;font-size:11px;">Order No</div><div style="font-weight:bold;">{{ order.order_no }}</div></div>
                <div><div style="color:#9ca3af;font-size:11px;">Date / Time</div><div style="font-weight:bold;">{{ order.created_at }}</div></div>
                <div><div style="color:#9ca3af;font-size:11px;">Customer</div><div style="font-weight:bold;">{{ order.customer_name }} ({{ order.customer_phone }})</div></div>
                <div><div style="color:#9ca3af;font-size:11px;">Payment Method</div><div style="font-weight:bold;">{{ order.payment_details }}</div></div>
                <div><div style="color:#9ca3af;font-size:11px;">Credit Balance</div><div style="font-weight:bold;color:#16a34a;">RM {{ "%.2f"|format(order.customer_credits) }}</div></div>
            </div>

            <h3 style="font-size:15px;margin:0 0 8px;">Items Purchased</h3>
            <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:16px;">
                <thead>
                    <tr style="border-bottom:1px solid #ddd;background:#f9fafb;">
                        <th style="text-align:left;padding:7px;">Item</th>
                        <th style="text-align:left;padding:7px;">Staff</th>
                        <th style="text-align:right;padding:7px;">Original</th>
                        <th style="text-align:right;padding:7px;">Disc. / Adj.</th>
                        <th style="text-align:right;padding:7px;">Price</th>
                    </tr>
                </thead>
                <tbody>
                    {% for item in items %}
                    <tr style="border-bottom:1px solid #eee;">
                        <td style="padding:7px;">{{ item.item_name }}{% if item.note_display %}<div style="font-size:11px;color:#b45309;">{{ item.note_display }}</div>{% endif %}</td>
                        <td style="padding:7px;color:#4f46e5;">
                            {% if item.collaborators %}{% for c in item.collaborators %}<div>{{ c.staff_name }}</div>{% endfor %}
                            {% elif item.staff_name %}<div>{{ item.staff_name }}</div>
                            {% else %}-{% endif %}
                        </td>
                        <td style="text-align:right;padding:7px;color:#6b7280;">{{ "%.2f"|format(item.orig_display) }}</td>
                        <td style="text-align:right;padding:7px;color:#dc2626;">
                            {% if item.disc_display > 0.004 %}
                                {% if item.adjusted %}Adj. -{{ "%.2f"|format(item.disc_display) }}
                                {% else %}-{{ "%.2f"|format(item.disc_display) }}<div style="font-size:10px;">({{ "%.0f"|format(item.disc_display / item.orig_display * 100) }}% off)</div>{% endif %}
                            {% elif item.disc_display < -0.004 %}<span style="color:#d97706;">Adj. +{{ "%.2f"|format(item.disc_display|abs) }}</span>
                            {% else %}-{% endif %}
                        </td>
                        <td style="text-align:right;padding:7px;font-weight:bold;">{{ "%.2f"|format(item.price) }}</td>
                    </tr>
                    {% endfor %}
                </tbody>
            </table>

            <div style="margin-left:auto;max-width:300px;font-size:14px;margin-bottom:22px;">
                <div style="display:flex;justify-content:space-between;padding:3px 0;color:#6b7280;"><span>Original Total</span><span>RM {{ "%.2f"|format(summary.items_original) }}</span></div>
                {% if summary.items_discount > 0 %}
                <div style="display:flex;justify-content:space-between;padding:3px 0;color:#dc2626;"><span>Item Discounts</span><span>- RM {{ "%.2f"|format(summary.items_discount) }}</span></div>
                {% endif %}
                {% if summary.items_adjust|abs >= 0.01 %}
                <div style="display:flex;justify-content:space-between;padding:3px 0;color:#d97706;"><span>Price Adjustments</span><span>{{ '-' if summary.items_adjust > 0 else '+' }} RM {{ "%.2f"|format(summary.items_adjust|abs) }}</span></div>
                {% endif %}
                {% if summary.order_discount > 0 %}
                <div style="display:flex;justify-content:space-between;padding:3px 0;color:#dc2626;">
                    <span>Order Discount{% if order.discount_type != 'fixed' %} ({{ "%.1f"|format(order.discount_percent or 0) }}%){% endif %}</span>
                    <span>- RM {{ "%.2f"|format(summary.order_discount) }}</span>
                </div>
                {% endif %}
                {% if summary.adjustment != 0 %}
                <div style="display:flex;justify-content:space-between;padding:3px 0;color:#d97706;"><span>Adjustment</span><span>{{ '+' if summary.adjustment > 0 else '-' }} RM {{ "%.2f"|format(summary.adjustment|abs) }}</span></div>
                {% endif %}
                <div style="display:flex;justify-content:space-between;border-top:2px solid #111;margin-top:6px;padding-top:8px;font-size:18px;font-weight:bold;">
                    <span>Total</span><span style="color:#dc2626;">RM {{ "%.2f"|format(order.total_amount) }}</span>
                </div>
            </div>

            {% if order.remark %}
            <div style="background:#fffbeb;border:1px solid #fde68a;border-radius:6px;padding:10px 12px;font-size:13px;color:#92400e;margin-bottom:22px;">
                <div style="font-size:11px;color:#b45309;margin-bottom:2px;">Remark</div>{{ order.remark }}
            </div>
            {% endif %}

            {% if note_lines %}
            <div style="background:#f5f3ff;border:1px solid #ddd6fe;border-radius:6px;padding:10px 12px;font-size:11px;color:#6d28d9;margin-bottom:18px;">
                {% for ln in note_lines %}<div>{{ ln }}</div>{% endfor %}
            </div>
            {% endif %}

            <div style="display:flex;gap:10px;flex-wrap:wrap;">
                <a href="/receipt/{{ order.customer_token }}/{{ order.id }}" target="_blank" style="flex:1;text-align:center;padding:12px;background:#dc2626;color:white;text-decoration:none;border-radius:6px;font-weight:bold;">📄 查看真正的 PDF 收据</a>
                <a href="/admin/order/whatsapp/{{ order.id }}" target="_blank" style="flex:1;text-align:center;padding:12px;background:#25d366;color:white;text-decoration:none;border-radius:6px;font-weight:bold;">💬 发送 WhatsApp</a>
                <a href="/admin/orders" style="padding:12px 15px;background:#4f46e5;color:white;text-decoration:none;border-radius:6px;font-weight:bold;">返回</a>
            </div>
        </div>
    """, order=order, items=items, summary=summary, note_lines=note_lines)

@app.route("/admin/order/void/<int:id>")
@admin_required
def void_order(id):
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM orders WHERE id = %s AND status = 'NORMAL'", (id,))
            order = cursor.fetchone()
            if not order: return redirect(url_for("admin_orders"))
            
            cust_id = order["customer_id"]
            total = order["total_amount"]
            payment = order["payment_details"]
            
            cursor.execute("SELECT * FROM order_items WHERE order_id = %s", (id,))
            items = cursor.fetchall()
            cursor.execute("SELECT credits FROM customers WHERE id = %s", (cust_id,))
            cust = cursor.fetchone()
            current_credits = cust["credits"] if cust else 0.0
            
            for item in items:
                cursor.execute("SELECT credit_value, category_type, stock_qty FROM services WHERE name = %s", (item["item_name"],))
                srv = cursor.fetchone()
                if srv and srv["credit_value"] > 0:
                    current_credits -= srv["credit_value"]
                # 作废订单时把之前扣掉的零售产品库存补回去
                if srv and srv["category_type"] == "Products" and srv["stock_qty"] is not None:
                    cursor.execute("UPDATE services SET stock_qty = stock_qty + 1 WHERE name = %s", (item["item_name"],))
            
            if payment == "Credit Balance Deduct":
                current_credits += total
                
            cursor.execute("UPDATE customers SET credits = %s WHERE id = %s", (max(0.0, current_credits), cust_id))
            cursor.execute("UPDATE orders SET status = 'VOID' WHERE id = %s", (id,))

            # 这一单用掉的有效期 Credit：按原来的券退回去（已经过期的券，退回的钱留在不过期的储值里，不让顾客吃亏）
            today_str = today_my().strftime("%Y-%m-%d")
            cursor.execute("""
                SELECT u.lot_id, u.amount, l.expires_at FROM credit_lot_usage u
                JOIN credit_lots l ON l.id = u.lot_id WHERE u.order_id = %s
            """, (id,))
            for u in cursor.fetchall():
                if u["expires_at"] is None or u["expires_at"] >= today_str:
                    cursor.execute("UPDATE credit_lots SET remaining = remaining + %s WHERE id = %s", (u["amount"], u["lot_id"]))
            cursor.execute("DELETE FROM credit_lot_usage WHERE order_id = %s", (id,))
            # 这一单买套餐产生的有效期储值券作废
            cursor.execute("UPDATE credit_lots SET remaining = 0 WHERE order_id = %s", (id,))
            # 如果这是某位朋友的「首单」，作废后推荐奖励也收回
            cursor.execute("SELECT id FROM referrals WHERE first_order_id = %s AND status = 'REWARDED'", (id,))
            rrow = cursor.fetchone()
            if rrow:
                revoke_referral(cursor, rrow["id"], "朋友的首单已作废")
            conn.commit()
        
    return redirect(url_for("admin_orders"))

@app.route("/admin/reports")
@admin_required
def admin_reports():
    with get_db() as conn:
        with conn.cursor() as cursor:
            days_data = []
            now_dt = datetime.now(MY_TZ)
            range_start = (now_dt - timedelta(days=89)).strftime("%Y-%m-%d")
            # 一次性按天汇总最近 90 天的订单数据，避免 90 次单独查询
            # 「实收」= 现金/刷卡/TNG；「Credit 扣款」= 用储值余额抵扣的单（钱在充值时已经算过，所以分开列）
            cursor.execute("""
                SELECT LEFT(created_at, 10) as day_str, COUNT(id) as cnt,
                       SUM(CASE WHEN payment_details = 'Credit Balance Deduct' THEN 0 ELSE total_amount END) as received,
                       SUM(CASE WHEN payment_details = 'Credit Balance Deduct' THEN total_amount ELSE 0 END) as credit_used
                FROM orders
                WHERE status = 'NORMAL' AND created_at >= %s
                GROUP BY LEFT(created_at, 10)
            """, (range_start,))
            day_map = {row["day_str"]: row for row in cursor.fetchall()}
            # 其中用掉的「赠送 / 推荐奖励 Credit」= 推荐活动的真实成本
            cursor.execute("""
                SELECT LEFT(o.created_at, 10) AS day_str, SUM(u.amount) AS amt
                FROM credit_lot_usage u
                JOIN credit_lots l ON l.id = u.lot_id
                JOIN orders o ON o.id = u.order_id
                WHERE o.status = 'NORMAL' AND l.kind IN ('R20', 'B5', 'B20', 'gift') AND o.created_at >= %s
                GROUP BY LEFT(o.created_at, 10)
            """, (range_start,))
            gift_map = {r["day_str"]: float(r["amt"] or 0) for r in cursor.fetchall()}
            for i in range(90):
                d = now_dt - timedelta(days=i)
                d_str = d.strftime("%Y-%m-%d")
                row = day_map.get(d_str)
                cnt = row["cnt"] if row and row["cnt"] else 0
                received = row["received"] if row and row["received"] else 0.0
                credit_used = row["credit_used"] if row and row["credit_used"] else 0.0
                days_data.append({"date_str": d_str, "count": cnt, "received": received, "credit_used": credit_used, "gift_used": gift_map.get(d_str, 0.0)})

    # 按月份分组，每个月一个可折叠区块，带当月小计
    month_groups = []
    month_lookup = {}
    for d in days_data:
        month_key = d["date_str"][:7]
        if month_key not in month_lookup:
            group = {"month": month_key, "days": [], "received": 0.0, "credit_used": 0.0, "gift_used": 0.0, "count": 0}
            month_lookup[month_key] = group
            month_groups.append(group)
        g = month_lookup[month_key]
        g["days"].append(d)
        g["received"] += d["received"]
        g["credit_used"] += d["credit_used"]
        g["count"] += d["count"]
        g["gift_used"] += d["gift_used"]

    return render_template_string(LAYOUT_TEMPLATE.replace("{% block content %}{% endblock %}", """
        <div class="bg-white p-6 rounded shadow space-y-3">
            <h2 class="text-xl font-bold text-indigo-600">📊 最近 90 天营业报表（按月分组）</h2>
            <p class="text-xs text-gray-500">「实收」是现金 / 刷卡 / TNG 实际收到的钱；「Credit 扣款」是顾客用储值余额抵扣的单，钱在充值那天已经算过，所以单独列出来，不要跟实收加在一起。</p>
            {% for g in month_groups %}
            <details class="border border-gray-100 rounded-xl overflow-hidden" {% if loop.first %}open{% endif %}>
                <summary class="cursor-pointer bg-gray-50 px-4 py-3 flex flex-wrap justify-between items-center gap-2 font-bold text-gray-800 hover:bg-gray-100">
                    <span>{{ g.month }}</span>
                    <span class="text-sm font-normal text-gray-500">{{ g.count }} 单 · 实收 <span class="text-green-600 font-bold">RM {{ "%.2f"|format(g.received) }}</span> · <span class="text-purple-600 font-bold">💎 Credit 扣款 RM {{ "%.2f"|format(g.credit_used) }}</span> <span class="text-xs text-gray-400">（其中赠送 Credit RM {{ "%.2f"|format(g.gift_used) }}）</span></span>
                </summary>
                <table class="w-full text-left border-collapse">
                    <thead>
                        <tr class="border-b bg-gray-50 text-xs text-gray-400">
                            <th class="p-2">日期</th>
                            <th class="p-2">完成订单数</th>
                            <th class="p-2">实收 (RM)</th>
                            <th class="p-2">💎 Credit 扣款 (RM)</th>
                            <th class="p-2">其中：赠送 Credit（推荐成本）</th>
                        </tr>
                    </thead>
                    <tbody>
                        {% for d in g.days %}
                        <tr class="border-b hover:bg-gray-50">
                            <td class="p-2 font-bold">{{ d.date_str }}</td>
                            <td class="p-2">{{ d.count }} 单</td>
                            <td class="p-2 font-bold text-green-600">RM {{ "%.2f"|format(d.received) }}</td>
                            <td class="p-2 font-bold text-purple-600">RM {{ "%.2f"|format(d.credit_used) }}</td>
                            <td class="p-2 text-gray-500">RM {{ "%.2f"|format(d.gift_used) }}</td>
                        </tr>
                        {% endfor %}
                    </tbody>
                </table>
            </details>
            {% endfor %}
        </div>
    """), month_groups=month_groups)

def get_staff_payroll(month_prefix):
    """按月汇总每位员工的销售额与佣金（新版协作记录 + 兼容更新前的旧版单员工记录）"""
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT staff_name, SUM(item_count) as item_count, SUM(total_sales) as total_sales, SUM(total_commission) as total_commission
                FROM (
                    SELECT os.staff_name as staff_name,
                           COUNT(os.id) as item_count,
                           SUM(i.price) as total_sales,
                           SUM(os.commission_amount) as total_commission
                    FROM order_item_staff os
                    JOIN order_items i ON os.order_item_id = i.id
                    JOIN orders o ON i.order_id = o.id
                    WHERE o.status = 'NORMAL' AND o.created_at LIKE %s
                    GROUP BY os.staff_name

                    UNION ALL

                    SELECT i.staff_name as staff_name,
                           COUNT(i.id) as item_count,
                           SUM(i.price) as total_sales,
                           SUM(i.commission) as total_commission
                    FROM order_items i
                    JOIN orders o ON i.order_id = o.id
                    WHERE o.status = 'NORMAL' AND o.created_at LIKE %s
                      AND i.staff_name IS NOT NULL AND i.staff_name != ''
                      AND NOT EXISTS (SELECT 1 FROM order_item_staff os2 WHERE os2.order_item_id = i.id)
                    GROUP BY i.staff_name
                ) combined
                GROUP BY staff_name
                ORDER BY total_commission DESC
            """, (f"{month_prefix}%", f"{month_prefix}%"))
            return cursor.fetchall()

PAYROLL_TEMPLATE = """
    <div class="bg-white p-6 rounded shadow space-y-4">
        <div class="flex flex-col md:flex-row justify-between items-start md:items-center gap-4">
            <h2 class="text-xl font-bold text-indigo-600">💰 月结员工薪资 / 佣金报表</h2>
            <form action="/admin/payroll" method="GET" class="flex gap-2 items-center">
                <input type="month" name="month" value="{{ month }}" class="border rounded px-3 py-1.5 text-sm">
                <button class="bg-indigo-600 text-white px-3 py-1.5 rounded text-sm font-bold">查看</button>
            </form>
        </div>

        <table class="w-full text-left border-collapse">
            <thead>
                <tr class="border-b bg-gray-50 text-sm">
                    <th class="p-2">员工姓名</th>
                    <th class="p-2">服务项目数</th>
                    <th class="p-2">总销售额 (RM)</th>
                    <th class="p-2 text-green-700">应发佣金 (RM)</th>
                </tr>
            </thead>
            <tbody>
                {% for sp in payroll %}
                <tr class="border-b">
                    <td class="p-2 font-bold">{{ sp.staff_name }}</td>
                    <td class="p-2">{{ sp.item_count }}</td>
                    <td class="p-2 font-bold">RM {{ "%.2f"|format(sp.total_sales) }}</td>
                    <td class="p-2 font-bold text-green-600">RM {{ "%.2f"|format(sp.total_commission) }}</td>
                </tr>
                {% else %}
                <tr><td colspan="4" class="p-3 text-gray-400">该月暂无佣金记录</td></tr>
                {% endfor %}
            </tbody>
            {% if payroll %}
            <tfoot>
                <tr class="border-t-2 font-bold bg-gray-50">
                    <td class="p-2">合计</td>
                    <td class="p-2">{{ payroll|sum(attribute='item_count') }}</td>
                    <td class="p-2">RM {{ "%.2f"|format(payroll|sum(attribute='total_sales')) }}</td>
                    <td class="p-2 text-green-700">RM {{ "%.2f"|format(payroll|sum(attribute='total_commission')) }}</td>
                </tr>
            </tfoot>
            {% endif %}
        </table>

        <div class="flex gap-2">
            <a href="/admin/payroll/export?month={{ month }}" class="bg-green-600 text-white px-4 py-2 rounded text-sm font-bold hover:bg-green-700">📥 导出 Excel</a>
            <a href="/admin/payroll/print?month={{ month }}" target="_blank" class="bg-indigo-600 text-white px-4 py-2 rounded text-sm font-bold hover:bg-indigo-700">🖨️ 打印 / 另存为 PDF</a>
        </div>
    </div>
"""

@app.route("/admin/payroll")
@admin_required
def admin_payroll():
    month = request.args.get("month") or datetime.now(MY_TZ).strftime("%Y-%m")
    payroll = get_staff_payroll(month)
    return render_template_string(LAYOUT_TEMPLATE.replace("{% block content %}{% endblock %}", PAYROLL_TEMPLATE), payroll=payroll, month=month)

@app.route("/admin/payroll/export")
@admin_required
def admin_payroll_export():
    month = request.args.get("month") or datetime.now(MY_TZ).strftime("%Y-%m")
    payroll = get_staff_payroll(month)
    try:
        from openpyxl import Workbook
    except ImportError:
        return "导出 Excel 需要先在 requirements.txt 里加上 openpyxl 这个库，重新部署后再试一次。", 500

    wb = Workbook()
    ws = wb.active
    ws.title = f"{month} 薪资报表"
    ws.append(["员工姓名", "服务项目数", "总销售额 (RM)", "应发佣金 (RM)"])
    total_items, total_sales, total_commission = 0, 0.0, 0.0
    for sp in payroll:
        ws.append([sp["staff_name"], sp["item_count"], round(sp["total_sales"], 2), round(sp["total_commission"], 2)])
        total_items += sp["item_count"]
        total_sales += sp["total_sales"]
        total_commission += sp["total_commission"]
    ws.append(["合计", total_items, round(total_sales, 2), round(total_commission, 2)])

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return send_file(
        buf,
        as_attachment=True,
        download_name=f"payroll_{month}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

@app.route("/admin/payroll/print")
@admin_required
def admin_payroll_print():
    month = request.args.get("month") or datetime.now(MY_TZ).strftime("%Y-%m")
    payroll = get_staff_payroll(month)
    return render_template_string("""
        <div style="max-width:650px;margin:40px auto;padding:25px;border:1px solid #ccc;font-family:sans-serif;border-radius:8px;background:#fff;">
            <h2 style="color:#4f46e5;">Dew Hair Salon - {{ month }} 员工薪资 / 佣金报表</h2>
            <hr style="border:0;border-top:1px solid #eee;margin:15px 0;">
            <table style="width:100%;border-collapse:collapse;font-size:14px;">
                <thead>
                    <tr style="border-bottom:1px solid #ddd;background:#f9fafb;">
                        <th style="text-align:left;padding:8px;">员工姓名</th>
                        <th style="text-align:right;padding:8px;">服务项目数</th>
                        <th style="text-align:right;padding:8px;">总销售额 (RM)</th>
                        <th style="text-align:right;padding:8px;">应发佣金 (RM)</th>
                    </tr>
                </thead>
                <tbody>
                    {% for sp in payroll %}
                    <tr style="border-bottom:1px solid #eee;">
                        <td style="padding:8px;">{{ sp.staff_name }}</td>
                        <td style="text-align:right;padding:8px;">{{ sp.item_count }}</td>
                        <td style="text-align:right;padding:8px;">RM {{ "%.2f"|format(sp.total_sales) }}</td>
                        <td style="text-align:right;padding:8px;color:green;font-weight:bold;">RM {{ "%.2f"|format(sp.total_commission) }}</td>
                    </tr>
                    {% else %}
                    <tr><td colspan="4" style="padding:8px;color:#999;">该月暂无佣金记录</td></tr>
                    {% endfor %}
                </tbody>
            </table>
            <div style="margin-top:20px;">
                <button onclick="window.print()" style="padding:12px 20px;background:#10b981;color:white;border:none;border-radius:6px;font-weight:bold;cursor:pointer;">📥 打印 / 另存为 PDF</button>
            </div>
        </div>
    """, payroll=payroll, month=month)

@app.route("/admin/pos")
@admin_required
def admin_pos():
    sweep_and_commit()
    prefill_customer_id = request.args.get("customer_id", type=int)
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM services WHERE COALESCE(is_active, TRUE) = TRUE ORDER BY sub_category, name")
            services = cursor.fetchall()
            cursor.execute("SELECT * FROM stylists")
            stylists = cursor.fetchall()
            cursor.execute("SELECT * FROM customers")
            customers = cursor.fetchall()
            sync_service_categories(cursor)
            conn.commit()
            cursor.execute("SELECT name FROM service_categories ORDER BY name")
            pos_categories = [r["name"] for r in cursor.fetchall()]
    stylists_json = json.dumps([
        {"name": st["name"], "title": st["title"], "commission_type": st["commission_type"], "commission_value": st["commission_value"]}
        for st in stylists
    ])
    prefill_customer = next((c for c in customers if c["id"] == prefill_customer_id), None) if prefill_customer_id else None
    customers_json = json.dumps([{"id": c["id"], "name": c["name"], "phone": c["phone"], "credits": c["credits"]} for c in customers])
    return render_template_string(LAYOUT_TEMPLATE.replace("{% block content %}{% endblock %}", """
        <div class="grid grid-cols-1 md:grid-cols-3 gap-6">
            <div class="md:col-span-2 bg-white p-5 rounded-2xl shadow-sm border border-gray-100">
                <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-4">
                    <h2 class="text-lg font-bold text-gray-900">Point of Sale</h2>
                    <input type="text" id="pos_search" oninput="filterPOS()" placeholder="🔍 搜索项目名称..." class="border border-gray-200 rounded-lg px-3 py-2 text-sm w-full sm:w-56 focus:border-indigo-500 focus:outline-none">
                </div>

                <!-- 分类标签页 -->
                <div class="flex gap-2 overflow-x-auto pb-3 mb-3 border-b border-gray-100">
                    <button onclick="filterPOS('__all__')" data-cat-btn="__all__" class="pos-tab flex-shrink-0 px-3.5 py-1.5 rounded-full text-xs font-bold bg-indigo-600 text-white">全部</button>
                    {% for c in pos_categories %}
                    <button onclick="filterPOS('{{ c }}')" data-cat-btn="{{ c }}" class="pos-tab flex-shrink-0 px-3.5 py-1.5 rounded-full text-xs font-bold bg-gray-100 text-gray-600 hover:bg-gray-200">{{ c }}</button>
                    {% endfor %}
                </div>

                <div class="grid grid-cols-2 sm:grid-cols-3 gap-3" id="pos_grid">
                    {% for item in services %}
                    <button onclick="addToOrder('{{ item.name }}', {{ item.price }})" data-cat="{{ item.sub_category or item.category_type }}" data-name="{{ item.name|lower }}" class="pos-item p-3.5 border border-gray-100 rounded-xl hover:border-indigo-400 hover:shadow-md text-left transition bg-white">
                        <div class="flex items-center justify-between mb-1">
                            <span class="text-[10px] font-bold px-1.5 py-0.5 rounded bg-gray-100 text-gray-500">{{ item.category_type }}</span>
                        </div>
                        <div class="font-semibold text-gray-900 text-sm leading-snug">{{ item.name }}</div>
                        <div class="text-indigo-600 font-bold text-sm mt-1">RM {{ "%.2f"|format(item.price) }}</div>
                        {% if item.category_type == 'Products' %}
                            <div class="text-[10px] font-bold mt-1 {% if item.stock_qty is none or item.stock_qty <= 0 %}text-red-600{% elif item.stock_qty <= 5 %}text-orange-600{% else %}text-gray-400{% endif %}">
                                库存: {{ item.stock_qty if item.stock_qty is not none else 0 }}{% if item.stock_qty is not none and item.stock_qty <= 0 %} (缺货){% endif %}
                            </div>
                        {% endif %}
                    </button>
                    {% endfor %}
                </div>
                <p id="pos_empty_hint" class="hidden text-center text-gray-400 text-sm py-8">没有符合条件的项目</p>
            </div>
            <div class="bg-white p-5 rounded-2xl shadow-sm border border-gray-100 h-fit">
                <div class="flex items-center justify-between mb-3">
                    <h2 class="text-lg font-bold text-gray-900">当前订单结账</h2>
                    <button type="button" onclick="holdCurrentOrder()" class="text-xs font-bold text-indigo-600 bg-indigo-50 px-2.5 py-1.5 rounded-lg hover:bg-indigo-100">⏸ 暂存这单</button>
                </div>

                <div id="held_orders_panel" class="hidden mb-4 border border-amber-200 bg-amber-50 rounded-xl p-3">
                    <div class="text-xs font-bold text-amber-700 mb-2">🕒 暂存中的订单（点击可以继续结账）</div>
                    <div id="held_orders_list" class="space-y-1.5"></div>
                </div>

                <div id="order-items" class="min-h-[150px] border-b border-gray-100 mb-4 pb-2"><p class="text-gray-400 text-sm">点击左侧项目加入订单</p></div>

                <div class="mb-3 flex items-center justify-between gap-2">
                    <label class="text-xs font-semibold text-gray-500">整单折扣</label>
                    <div class="flex gap-1">
                        <select id="discount_type" onchange="renderCart()" class="border border-gray-200 rounded-lg p-1.5 text-xs">
                            <option value="percent">%</option>
                            <option value="fixed">RM</option>
                        </select>
                        <input type="number" id="discount_value" min="0" step="0.1" value="0" oninput="renderCart()" class="w-20 border border-gray-200 rounded-lg p-1.5 text-sm text-right">
                    </div>
                </div>
                <div class="text-sm text-gray-500 flex justify-between mb-1"><span>小计</span><span>RM <span id="subtotal-amount">0.00</span></span></div>
                <div class="text-sm text-red-500 flex justify-between mb-1" id="discount-row" style="display:none;"><span>折扣</span><span>- RM <span id="discount-amount">0.00</span></span></div>
                <div class="text-sm text-gray-400 flex justify-between mb-2 border-t border-gray-100 pt-2"><span>计算应付</span><span>RM <span id="calculated-total">0.00</span></span></div>
                <div class="flex items-center justify-between mb-4 bg-gray-50 rounded-xl p-3">
                    <div>
                        <div class="text-xs font-bold text-gray-700">实收金额（可手动改）</div>
                        <div class="text-[10px] text-gray-400">存款/顾客多给/抹零都可以直接改这里</div>
                    </div>
                    <div class="flex items-center gap-1">
                        <span class="text-red-600 font-bold text-sm">RM</span>
                        <input type="number" id="actual_amount_input" step="0.01" min="0" oninput="onActualAmountEdited()" class="w-24 border-2 border-red-200 rounded-lg p-1.5 text-right font-bold text-red-600 text-lg">
                    </div>
                </div>
                <div id="amount-override-hint" class="hidden text-xs text-amber-600 font-semibold mb-3 flex justify-between items-center bg-amber-50 rounded-lg px-3 py-2">
                    <span>⚠️ 实收金额已手动修改，跟计算出来的应付金额不一样</span>
                    <button type="button" onclick="resetActualAmount()" class="underline font-bold flex-shrink-0 ml-2">重置</button>
                </div>
                
                <form action="/admin/checkout" method="POST" onsubmit="clearPosState()">
                    <input type="hidden" name="cart_data" id="cart_data_input">
                    <input type="hidden" name="discount_type" id="discount_type_input" value="percent">
                    <input type="hidden" name="discount_value" id="discount_value_input" value="0">
                    <input type="hidden" name="actual_amount" id="actual_amount_form_input" value="0">
                    {% if prefill_customer %}
                    <div class="mb-3 p-2.5 bg-indigo-50 border border-indigo-100 rounded-lg text-xs text-indigo-700 font-semibold">
                        👤 已带入顾客: {{ prefill_customer.name }} ({{ prefill_customer.phone }})
                    </div>
                    {% endif %}
                    <div class="mb-3 relative">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">搜索已有会员 (输入姓名或电话)</label>
                        <input type="text" id="pos_cust_search" oninput="filterPosCustomerList(this)" onfocus="filterPosCustomerList(this)" placeholder="输入姓名或电话搜索..." autocomplete="off" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                        <div id="pos_cust_dropdown" class="hidden absolute z-20 bg-white border border-gray-200 rounded-lg shadow-lg max-h-48 overflow-y-auto w-full mt-1"></div>
                    </div>
                    <div class="mb-3">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">顾客姓名</label>
                        <input type="text" name="customer_name" id="cust_name" value="{{ prefill_customer.name if prefill_customer else '' }}" oninput="savePosState()" class="w-full border border-gray-200 rounded-lg p-2 text-sm" required>
                    </div>
                    <div class="mb-3">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">顾客电话</label>
                        <input type="text" name="customer_phone_input" id="cust_phone" value="{{ prefill_customer.phone if prefill_customer else '' }}" oninput="savePosState()" class="w-full border border-gray-200 rounded-lg p-2 text-sm" required>
                    </div>
                    <div class="mb-4">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">支付方式</label>
                        <select name="payment_method" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                            <option value="Cash">Cash (现金)</option>
                            <option value="Credit Card">Credit Card (刷卡)</option>
                            <option value="TNG / QRPay">TNG / QRPay (电子钱包)</option>
                            <option value="Credit Balance Deduct">Credit Balance Deduct (储值余额扣款)</option>
                        </select>
                    </div>
                    <div class="mb-4">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">备注 (会显示在单据上，选填)</label>
                        <input type="text" name="remark" oninput="savePosState()" placeholder="例如: 顾客要求下次换用敏感肌染发剂" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                    </div>
                    <div class="mb-4">
                        <label class="block text-xs font-semibold text-gray-500 mb-1">推荐人邀请码或电话（选填，朋友介绍来的新客才填）</label>
                        <input type="text" name="referrer_input" placeholder="例如: SARA7K2X 或 推荐人电话" class="w-full border border-gray-200 rounded-lg p-2 text-sm">
                    </div>
                    <button class="w-full bg-green-600 text-white font-bold py-3 rounded-xl hover:bg-green-700 shadow-sm">完成收款与记账</button>
                </form>
            </div>
        </div>
        
        <!-- 协作员工与佣金配置弹窗 -->
        <div id="staffModal" class="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 hidden">
            <div class="bg-white p-6 rounded-xl shadow-xl max-w-md w-full max-h-[85vh] overflow-y-auto">
                <h3 class="text-lg font-bold mb-1 text-indigo-600">编辑这个项目</h3>
                <p id="modal_item_name" class="text-sm font-medium text-gray-700 mb-3"></p>

                <div class="mb-4 bg-amber-50 border border-amber-100 rounded-lg p-3 space-y-2">
                    <div class="flex items-center justify-between">
                        <label class="text-xs font-bold text-gray-700">价格 / 折扣</label>
                        <span class="text-[10px] text-gray-400">原价 RM <span id="modal_original_price">0.00</span></span>
                    </div>
                    <div class="flex items-center gap-2">
                        <span class="text-xs text-gray-600 font-semibold w-10">折扣</span>
                        <select id="modal_disc_type" onchange="onItemDiscountEdited()" class="border border-amber-200 rounded-lg p-1.5 text-sm">
                            <option value="percent">%</option>
                            <option value="fixed">RM</option>
                        </select>
                        <input type="number" id="modal_disc_value" step="0.01" value="0" oninput="onItemDiscountEdited()" class="w-24 border-2 border-amber-200 rounded-lg p-1.5 text-right font-bold text-amber-700">
                        <button type="button" onclick="resetItemDiscount()" class="text-xs text-indigo-600 underline font-bold">恢复原价</button>
                    </div>
                    <div class="flex items-center gap-2">
                        <span class="text-xs text-gray-600 font-semibold w-10">收费</span>
                        <span class="text-amber-700 font-bold text-sm">RM</span>
                        <input type="number" id="modal_item_price" step="0.01" min="0" onchange="onItemPriceEdited()" class="w-28 border-2 border-amber-300 rounded-lg p-1.5 text-right font-bold">
                    </div>
                    <p class="text-[10px] text-gray-400">「收费」可以直接改成任何金额：比原价低（如 Deposit 只收 50）或比原价高（如收 100）都可以。</p>
                    <div>
                        <label class="block text-xs font-semibold text-gray-600 mb-1">说明（选填，会显示在单据的项目名下面，如 Deposit）</label>
                        <input type="text" id="modal_item_note" maxlength="100" oninput="onItemNoteEdited()" placeholder="例如: Deposit" class="w-full border border-gray-200 rounded-lg p-1.5 text-sm">
                    </div>
                </div>

                <h4 class="text-sm font-bold text-gray-700 mb-2">协作员工与佣金</h4>
                <div id="collaborator_list" class="space-y-2 mb-3"></div>

                <button type="button" onclick="addCollaboratorRow()" class="w-full border-2 border-dashed border-indigo-300 text-indigo-600 font-bold py-2 rounded text-sm hover:bg-indigo-50 mb-4">
                    + 添加协作员工
                </button>

                <div class="text-right text-sm font-bold text-gray-700 mb-4">
                    佣金总额: RM <span id="modal_total_commission">0.00</span>
                </div>

                <div class="flex justify-end gap-2">
                    <button type="button" onclick="closeStaffModal()" class="bg-gray-300 px-3 py-1.5 rounded text-sm font-bold">取消</button>
                    <button type="button" onclick="saveStaffModal()" class="bg-indigo-600 text-white px-4 py-1.5 rounded text-sm font-bold">确定保存</button>
                </div>
            </div>
        </div>

        <script>
            let cart = [];
            let editingIndex = null;
            let currentCat = '__all__';
            const STYLISTS = {{ stylists_json|safe }};

            // 用 localStorage 记住当前这一单，跳去别的页面再回来也不会丢
            function savePosState() {
                try {
                    localStorage.setItem('pos_cart_state', JSON.stringify({
                        cart: cart,
                        cust_name: document.getElementById('cust_name').value,
                        cust_phone: document.getElementById('cust_phone').value,
                        discount_type: document.getElementById('discount_type').value,
                        discount_value: document.getElementById('discount_value').value,
                        remark: document.querySelector('input[name="remark"]').value,
                        actual_amount: document.getElementById('actual_amount_input').value,
                        actual_amount_edited: actualAmountManuallyEdited,
                    }));
                } catch (e) {}
            }
            function clearPosState() {
                try { localStorage.removeItem('pos_cart_state'); } catch (e) {}
            }
            function restorePosState() {
                let saved = null;
                try { saved = JSON.parse(localStorage.getItem('pos_cart_state') || 'null'); } catch (e) {}
                if (!saved) return;
                cart = saved.cart || [];
                {% if not prefill_customer %}
                if (saved.cust_name) document.getElementById('cust_name').value = saved.cust_name;
                if (saved.cust_phone) document.getElementById('cust_phone').value = saved.cust_phone;
                {% endif %}
                if (saved.discount_type) document.getElementById('discount_type').value = saved.discount_type;
                if (saved.discount_value) document.getElementById('discount_value').value = saved.discount_value;
                if (saved.remark) document.querySelector('input[name="remark"]').value = saved.remark;
                if (saved.actual_amount_edited) {
                    actualAmountManuallyEdited = true;
                    document.getElementById('actual_amount_input').value = saved.actual_amount || '0';
                }
                renderCart();
            }
            document.addEventListener('DOMContentLoaded', function() {
                restorePosState();
                renderHeldOrdersList();
            });

            // 暂存多个顾客的订单：比如正在帮 A 结账时 B 也要买单，先把 A 这单存起来，处理完 B 再回来继续 A
            function getHeldOrders() {
                try { return JSON.parse(localStorage.getItem('pos_held_orders') || '[]'); } catch (e) { return []; }
            }
            function setHeldOrders(list) {
                try { localStorage.setItem('pos_held_orders', JSON.stringify(list)); } catch (e) {}
            }
            function holdCurrentOrder() {
                if (cart.length === 0) { alert('当前订单是空的，没有东西可以暂存'); return; }
                const held = getHeldOrders();
                held.push({
                    cart: cart,
                    cust_name: document.getElementById('cust_name').value,
                    cust_phone: document.getElementById('cust_phone').value,
                    discount_type: document.getElementById('discount_type').value,
                    discount_value: document.getElementById('discount_value').value,
                    remark: document.querySelector('input[name="remark"]').value,
                    savedAt: new Date().toLocaleTimeString('en-MY', {hour: '2-digit', minute: '2-digit'}),
                });
                setHeldOrders(held);
                // 清空当前这单，方便马上开始接待下一位顾客
                cart = [];
                document.getElementById('cust_name').value = '';
                document.getElementById('cust_phone').value = '';
                document.querySelector('input[name="remark"]').value = '';
                document.getElementById('discount_type').value = 'percent';
                document.getElementById('discount_value').value = '0';
                clearPosState();
                renderCart();
                renderHeldOrdersList();
            }
            function resumeHeldOrder(index) {
                const held = getHeldOrders();
                const item = held[index];
                if (!item) return;
                if (cart.length > 0) {
                    if (!confirm('当前订单还有未结账的项目，继续这个暂存单会覆盖掉当前内容，确定吗？')) return;
                }
                cart = item.cart || [];
                document.getElementById('cust_name').value = item.cust_name || '';
                document.getElementById('cust_phone').value = item.cust_phone || '';
                document.getElementById('discount_type').value = item.discount_type || 'percent';
                document.getElementById('discount_value').value = item.discount_value || '0';
                document.querySelector('input[name="remark"]').value = item.remark || '';
                held.splice(index, 1);
                setHeldOrders(held);
                renderCart();
                renderHeldOrdersList();
            }
            function deleteHeldOrder(index) {
                if (!confirm('确定删除这个暂存单吗？里面的内容会丢失。')) return;
                const held = getHeldOrders();
                held.splice(index, 1);
                setHeldOrders(held);
                renderHeldOrdersList();
            }
            function renderHeldOrdersList() {
                const held = getHeldOrders();
                const panel = document.getElementById('held_orders_panel');
                const list = document.getElementById('held_orders_list');
                if (held.length === 0) { panel.classList.add('hidden'); list.innerHTML = ''; return; }
                panel.classList.remove('hidden');
                list.innerHTML = held.map((item, i) => {
                    const total = (item.cart || []).reduce((s, it) => s + it.price, 0);
                    const name = item.cust_name || '未命名顾客';
                    return `<div class="flex items-center justify-between bg-white rounded-lg px-2.5 py-2 text-xs border border-amber-100">
                        <div class="cursor-pointer flex-grow" onclick="resumeHeldOrder(${i})">
                            <span class="font-bold text-gray-800">${name}</span>
                            <span class="text-gray-400">· ${item.cart.length}件 · RM${total.toFixed(2)} · ${item.savedAt}</span>
                        </div>
                        <button type="button" onclick="deleteHeldOrder(${i})" class="text-red-400 font-bold px-1.5">×</button>
                    </div>`;
                }).join('');
            }

            function filterPOS(cat) {
                if (cat !== undefined) currentCat = cat;
                document.querySelectorAll('.pos-tab').forEach(btn => {
                    const active = btn.getAttribute('data-cat-btn') === currentCat;
                    btn.className = 'pos-tab flex-shrink-0 px-3.5 py-1.5 rounded-full text-xs font-bold ' + (active ? 'bg-indigo-600 text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200');
                });
                const query = document.getElementById('pos_search').value.trim().toLowerCase();
                let visibleCount = 0;
                document.querySelectorAll('.pos-item').forEach(el => {
                    const matchesCat = currentCat === '__all__' || el.getAttribute('data-cat') === currentCat;
                    const matchesSearch = !query || el.getAttribute('data-name').includes(query);
                    const show = matchesCat && matchesSearch;
                    el.style.display = show ? '' : 'none';
                    if (show) visibleCount++;
                });
                document.getElementById('pos_empty_hint').classList.toggle('hidden', visibleCount > 0);
            }

            function addToOrder(name, price) {
                cart.push({name, price, original_price: price, disc_type: 'percent', disc_value: 0, price_adjusted: false, note: '', collaborators: []});
                renderCart();
            }

            // 根据员工自己设置的提成方式，自动算出这一笔项目该给他的建议佣金
            function calcSuggestedCommission(staffName, itemPrice) {
                const st = STYLISTS.find(s => s.name === staffName);
                if (!st) return 0;
                if (st.commission_type === 'percent') {
                    return Math.round(itemPrice * (st.commission_value / 100) * 100) / 100;
                }
                return st.commission_value;
            }

            // 根据项目的折扣类型/数值，算出折后价（item.price 永远是折后价，original_price 是原价）
            function applyItemDiscount(item) {
                const orig = item.original_price;
                let v = parseFloat(item.disc_value) || 0;
                if (v < 0) v = 0;
                let disc;
                if (item.disc_type === 'percent') { if (v > 100) v = 100; disc = orig * v / 100; }
                else { if (v > orig) v = orig; disc = v; }
                item.disc_value = v;
                item.price = Math.round((orig - disc) * 100) / 100;
            }

            function recalcCollaboratorCommissions(item) {
                (item.collaborators || []).forEach(c => {
                    if (c.staff) c.commission = calcSuggestedCommission(c.staff, item.price);
                });
                renderCollaboratorRows(item.collaborators || []);
            }

            function openStaffModal(index) {
                editingIndex = index;
                const item = cart[index];
                if (item.original_price === undefined) item.original_price = item.price;
                if (!item.disc_type) { item.disc_type = 'percent'; item.disc_value = 0; }
                document.getElementById('modal_item_name').innerText = "项目: " + item.name;
                document.getElementById('modal_original_price').innerText = item.original_price.toFixed(2);
                document.getElementById('modal_disc_type').value = item.disc_type;
                document.getElementById('modal_disc_value').value = item.disc_value || 0;
                document.getElementById('modal_item_price').value = item.price.toFixed(2);
                document.getElementById('modal_item_note').value = item.note || '';
                if (!item.collaborators || item.collaborators.length === 0) {
                    item.collaborators = [{staff: '', commission: 0}];
                }
                renderCollaboratorRows(item.collaborators);
                document.getElementById('staffModal').classList.remove('hidden');
            }

            // 用「折扣」改价：按 % 或 RM 从原价扣
            function onItemDiscountEdited() {
                const item = cart[editingIndex];
                if (!item) return;
                item.disc_type = document.getElementById('modal_disc_type').value;
                item.disc_value = parseFloat(document.getElementById('modal_disc_value').value) || 0;
                item.price_adjusted = false;
                applyItemDiscount(item);
                document.getElementById('modal_item_price').value = item.price.toFixed(2);
                recalcCollaboratorCommissions(item);
            }

            // 直接改「收费」：想收多少就是多少，可以比原价低（Deposit）也可以比原价高
            function onItemPriceEdited() {
                const item = cart[editingIndex];
                if (!item) return;
                let p = parseFloat(document.getElementById('modal_item_price').value);
                if (isNaN(p) || p < 0) p = 0;
                item.price = Math.round(p * 100) / 100;
                item.price_adjusted = Math.abs(item.price - item.original_price) >= 0.005;
                item.disc_type = 'fixed';
                item.disc_value = Math.round((item.original_price - item.price) * 100) / 100;
                document.getElementById('modal_disc_type').value = 'fixed';
                document.getElementById('modal_disc_value').value = item.disc_value;
                document.getElementById('modal_item_price').value = item.price.toFixed(2);
                recalcCollaboratorCommissions(item);
            }

            function resetItemDiscount() {
                const item = cart[editingIndex];
                if (!item) return;
                item.disc_type = 'percent';
                item.disc_value = 0;
                item.price_adjusted = false;
                document.getElementById('modal_disc_type').value = 'percent';
                document.getElementById('modal_disc_value').value = 0;
                applyItemDiscount(item);
                document.getElementById('modal_item_price').value = item.price.toFixed(2);
                recalcCollaboratorCommissions(item);
            }

            function onItemNoteEdited() {
                const item = cart[editingIndex];
                if (!item) return;
                item.note = document.getElementById('modal_item_note').value;
            }

            function renderCollaboratorRows(collaborators) {
                const list = document.getElementById('collaborator_list');
                list.innerHTML = '';
                collaborators.forEach((c, i) => {
                    const options = STYLISTS.map(st =>
                        `<option value="${st.name}" ${c.staff === st.name ? 'selected' : ''}>${st.name} (${st.title})</option>`
                    ).join('');
                    const row = document.createElement('div');
                    row.className = 'flex gap-2 items-center border rounded p-2 bg-gray-50';
                    row.innerHTML = `
                        <select class="collab-staff border rounded p-1.5 text-sm flex-grow" onchange="onCollaboratorStaffChange(${i}, this)">
                            <option value="">-- 选择员工 --</option>
                            ${options}
                        </select>
                        <input type="number" step="0.01" class="collab-commission border rounded p-1.5 text-sm w-24" value="${c.commission}" onchange="onCollaboratorCommissionChange(${i}, this)">
                        <button type="button" onclick="removeCollaboratorRow(${i})" class="text-red-500 font-bold px-1">×</button>
                    `;
                    list.appendChild(row);
                });
                updateModalTotal();
            }

            function currentItem() { return cart[editingIndex]; }

            function addCollaboratorRow() {
                currentItem().collaborators.push({staff: '', commission: 0});
                renderCollaboratorRows(currentItem().collaborators);
            }

            function removeCollaboratorRow(i) {
                currentItem().collaborators.splice(i, 1);
                renderCollaboratorRows(currentItem().collaborators);
            }

            function onCollaboratorStaffChange(i, sel) {
                const item = currentItem();
                item.collaborators[i].staff = sel.value;
                // 自动带入这位员工按自己提成设置算出的建议佣金，方便直接用或手动改
                item.collaborators[i].commission = calcSuggestedCommission(sel.value, item.price);
                renderCollaboratorRows(item.collaborators);
            }

            function onCollaboratorCommissionChange(i, input) {
                currentItem().collaborators[i].commission = parseFloat(input.value) || 0;
                updateModalTotal();
            }

            function updateModalTotal() {
                const item = currentItem();
                const total = (item.collaborators || []).reduce((sum, c) => sum + (parseFloat(c.commission) || 0), 0);
                document.getElementById('modal_total_commission').innerText = total.toFixed(2);
            }

            function closeStaffModal() {
                document.getElementById('staffModal').classList.add('hidden');
                editingIndex = null;
            }

            function saveStaffModal() {
                if (editingIndex !== null) {
                    // 去掉没有选员工的空行
                    cart[editingIndex].collaborators = (cart[editingIndex].collaborators || []).filter(c => c.staff);
                    renderCart();
                }
                closeStaffModal();
            }

            function removeFromCart(index) {
                cart.splice(index, 1);
                renderCart();
            }

            function renderCart() {
                const container = document.getElementById('order-items');
                let subtotal = 0; container.innerHTML = '';
                cart.forEach((item, index) => {
                    subtotal += item.price;
                    const collabs = item.collaborators || [];
                    const staffSummary = collabs.length > 0
                        ? collabs.map(c => `${c.staff}(RM${c.commission.toFixed(2)})`).join(' + ')
                        : '无';
                    const isDiscounted = item.original_price !== undefined && Math.abs(item.original_price - item.price) >= 0.005;
                    const priceHtml = isDiscounted
                        ? `<span class="text-gray-400 line-through text-xs mr-1">RM${item.original_price.toFixed(2)}</span><span class="font-bold text-amber-600">RM ${item.price.toFixed(2)}</span>`
                        : `<span class="font-bold">RM ${item.price.toFixed(2)}</span>`;
                    container.innerHTML += `
                        <div class="flex justify-between items-center py-2 border-b text-sm">
                            <div>
                                <div class="font-bold">${item.name}${item.note ? ' <span class="text-[10px] font-normal text-amber-600">(' + String(item.note).replace(/</g, '&lt;') + ')</span>' : ''}</div>
                                <div class="text-xs text-gray-500">协作员工: ${staffSummary}</div>
                            </div>
                            <div class="flex items-center gap-2">
                                ${priceHtml}
                                <button type="button" onclick="openStaffModal(${index})" class="text-indigo-600 text-xs bg-indigo-50 px-2 py-1 rounded font-bold">✎ 编辑</button>
                                <button type="button" onclick="removeFromCart(${index})" class="text-red-500 font-bold">×</button>
                            </div>
                        </div>`;
                });
                const discountType = document.getElementById('discount_type').value;
                let discountValue = parseFloat(document.getElementById('discount_value').value) || 0;
                if (discountValue < 0) discountValue = 0;
                let discountAmt;
                if (discountType === 'percent') {
                    if (discountValue > 100) discountValue = 100;
                    discountAmt = subtotal * (discountValue / 100);
                } else {
                    if (discountValue > subtotal) discountValue = subtotal;
                    discountAmt = discountValue;
                }
                const finalTotal = Math.max(0, subtotal - discountAmt);

                document.getElementById('subtotal-amount').innerText = subtotal.toFixed(2);
                document.getElementById('discount-row').style.display = discountAmt > 0 ? 'flex' : 'none';
                document.getElementById('discount-amount').innerText = discountAmt.toFixed(2);
                document.getElementById('calculated-total').innerText = finalTotal.toFixed(2);
                document.getElementById('discount_type_input').value = discountType;
                document.getElementById('discount_value_input').value = discountValue;
                document.getElementById('cart_data_input').value = JSON.stringify(cart);

                // 实收金额：只要顾客/收银员没有手动改过，就跟着计算结果自动同步；改过了就不再自动覆盖
                if (!actualAmountManuallyEdited) {
                    document.getElementById('actual_amount_input').value = finalTotal.toFixed(2);
                }
                document.getElementById('actual_amount_form_input').value = document.getElementById('actual_amount_input').value;
                checkAmountOverride();
                savePosState();
            }

            let actualAmountManuallyEdited = false;
            function onActualAmountEdited() {
                actualAmountManuallyEdited = true;
                document.getElementById('actual_amount_form_input').value = document.getElementById('actual_amount_input').value;
                checkAmountOverride();
                savePosState();
            }
            function resetActualAmount() {
                actualAmountManuallyEdited = false;
                document.getElementById('actual_amount_input').value = document.getElementById('calculated-total').innerText;
                document.getElementById('actual_amount_form_input').value = document.getElementById('actual_amount_input').value;
                checkAmountOverride();
                savePosState();
            }
            function checkAmountOverride() {
                const calc = parseFloat(document.getElementById('calculated-total').innerText) || 0;
                const actual = parseFloat(document.getElementById('actual_amount_input').value) || 0;
                document.getElementById('amount-override-hint').classList.toggle('hidden', Math.abs(calc - actual) < 0.005);
            }

            const POS_CUSTOMERS = {{ customers_json|safe }};
            function filterPosCustomerList(input) {
                const query = input.value.trim().toLowerCase();
                const dropdown = document.getElementById('pos_cust_dropdown');
                if (!query) { dropdown.classList.add('hidden'); dropdown.innerHTML = ''; return; }
                const matches = POS_CUSTOMERS.filter(c =>
                    c.name.toLowerCase().includes(query) || c.phone.includes(query)
                ).slice(0, 8);
                if (matches.length === 0) {
                    dropdown.innerHTML = '<div class="px-3 py-2 text-sm text-gray-400">没有找到匹配的会员</div>';
                    dropdown.classList.remove('hidden');
                    return;
                }
                dropdown.innerHTML = matches.map(c =>
                    `<div onclick="selectPosCustomer(${c.id})" class="px-3 py-2 hover:bg-indigo-50 cursor-pointer text-sm border-b last:border-b-0">
                        <span class="font-semibold">${c.name}</span> <span class="text-gray-400">(${c.phone})</span>
                        <span class="text-green-600 text-xs float-right">RM ${c.credits.toFixed(2)}</span>
                     </div>`
                ).join('');
                dropdown.classList.remove('hidden');
            }
            function selectPosCustomer(id) {
                const c = POS_CUSTOMERS.find(x => x.id === id);
                if (!c) return;
                document.getElementById('pos_cust_search').value = c.name + ' (' + c.phone + ')';
                document.getElementById('cust_name').value = c.name;
                document.getElementById('cust_phone').value = c.phone;
                document.getElementById('pos_cust_dropdown').classList.add('hidden');
            }
            document.addEventListener('click', function(e) {
                if (!e.target.closest('#pos_cust_search') && !e.target.closest('#pos_cust_dropdown')) {
                    document.getElementById('pos_cust_dropdown').classList.add('hidden');
                }
            });
        </script>
    """), services=services, stylists=stylists, customers=customers, stylists_json=stylists_json, pos_categories=pos_categories, prefill_customer=prefill_customer, customers_json=customers_json)

@app.route("/admin/checkout", methods=["POST"])
@admin_required
def checkout():
    try:
        cart_data = json.loads(request.form.get("cart_data", "[]"))
        if not cart_data:
            return "订单不能为空", 400
        name = request.form.get("customer_name")
        phone = request.form.get("customer_phone_input") or request.form.get("customer_phone")
        pay_method = request.form.get("payment_method")
        remark = (request.form.get("remark") or "").strip()
        referrer_input = (request.form.get("referrer_input") or "").strip()
        subtotal = sum(item["price"] for item in cart_data)
        discount_type = request.form.get("discount_type", "percent")
        discount_value = float(request.form.get("discount_value", 0) or 0)
        discount_value = max(0.0, discount_value)
        if discount_type == "fixed":
            discount_amount = min(discount_value, subtotal)
            discount_percent_stored = round((discount_amount / subtotal * 100), 2) if subtotal > 0 else 0.0
        else:
            discount_value = min(discount_value, 100.0)
            discount_amount = round(subtotal * (discount_value / 100), 2)
            discount_percent_stored = discount_value
        calculated_total = round(subtotal - discount_amount, 2)

        # 实收金额：收银台可以手动改成跟计算结果不一样的数字（比如订金、顾客多给、抹零），这里就按实际收的这个数来记账
        try:
            actual_amount = float(request.form.get("actual_amount", calculated_total) or calculated_total)
        except (TypeError, ValueError):
            actual_amount = calculated_total
        actual_amount = max(0.0, round(actual_amount, 2))
        total = actual_amount

        if abs(actual_amount - calculated_total) >= 0.01:
            note = f"[实收 RM{actual_amount:.2f}，按单价计算应付 RM{calculated_total:.2f}]"
            remark = f"{remark} {note}".strip() if remark else note
        
        current_time_str = get_current_time()
        order_no = "INV" + datetime.now(MY_TZ).strftime("%Y%m%d%H%M%S")
        ref_msgs = []
        
        with get_db() as conn:
            with conn.cursor() as cursor:
                sweep_expired_credits(cursor)  # 先把已经过期的 Credit 清掉，余额才准
                cfg = load_ref_settings(cursor)
                cursor.execute("SELECT id, token, credits FROM customers WHERE phone = %s", (phone,))
                cust = cursor.fetchone()
                if cust:
                    cust_id = cust["id"]
                    cust_token = cust["token"]
                    current_credits = cust["credits"]
                else:
                    cust_token = secrets.token_hex(8)
                    cursor.execute("INSERT INTO customers (name, phone, token, credits) VALUES (%s, %s, %s, 0.0) RETURNING id", (name, phone, cust_token))
                    cust_id = cursor.fetchone()["id"]
                    current_credits = 0.0

                # 新客由朋友推荐：必须在这一单入账之前记录推荐人（只有还没付过款的新客才算）
                if referrer_input:
                    ok, msg = link_referral(cursor, cust_id, referrer_input, cfg)
                    ref_msgs.append(("✅ " if ok else "⚠️ ") + msg)

                topup_credits = []
                for item in cart_data:
                    cursor.execute("SELECT credit_value, category_type, stock_qty FROM services WHERE name = %s", (item["name"],))
                    srv = cursor.fetchone()
                    if srv and srv["credit_value"] > 0:
                        current_credits += srv["credit_value"]
                        topup_credits.append(srv["credit_value"])
                        cursor.execute("UPDATE customers SET credits = %s WHERE id = %s", (current_credits, cust_id))
                    # 零售产品每卖出一件自动扣一次库存（库存不会扣成负数）
                    if srv and srv["category_type"] == "Products" and srv["stock_qty"] is not None:
                        new_stock = max(0, srv["stock_qty"] - 1)
                        cursor.execute("UPDATE services SET stock_qty = %s WHERE name = %s", (new_stock, item["name"]))

                if pay_method == "Credit Balance Deduct":
                    if current_credits < total: return "结算失败：该顾客 Credit 余额不足！", 400
                    current_credits -= total
                    cursor.execute("UPDATE customers SET credits = %s WHERE id = %s", (current_credits, cust_id))
                    
                cursor.execute("INSERT INTO orders (order_no, customer_id, total_amount, payment_details, status, created_at, discount_percent, discount_type, discount_amount, remark) VALUES (%s, %s, %s, %s, 'NORMAL', %s, %s, %s, %s, %s) RETURNING id", (order_no, cust_id, total, pay_method, current_time_str, discount_percent_stored, discount_type, discount_amount, remark))
                order_id = cursor.fetchone()["id"]

                # 后台设置了「顾客充值 Credit 有效期」时，这次充值产生的 Credit 带到期日
                topup_months = cfg_int(cfg, "topup_valid_months")
                if topup_months > 0:
                    topup_exp = add_months(today_my(), topup_months).strftime("%Y-%m-%d")
                    for cv in topup_credits:
                        cursor.execute("""
                            INSERT INTO credit_lots (customer_id, amount, remaining, kind, reason, created_at, expires_at, order_id)
                            VALUES (%s, %s, %s, 'topup', %s, %s, %s, %s)
                        """, (cust_id, cv, cv, "Top-up credit", current_time_str, topup_exp, order_id))

                # 用储值付款：优先用快到期的 Credit，并记录每张券用了多少
                if pay_method == "Credit Balance Deduct":
                    allocate_credit_to_lots(cursor, cust_id, order_id, total)
                
                for item in cart_data:
                    collaborators = item.get("collaborators", [])
                    # 兼容旧版单员工数据结构（如果前端还是传 staff/commission 单字段）
                    if not collaborators and item.get("staff"):
                        collaborators = [{"staff": item.get("staff"), "commission": item.get("commission", 0.0)}]

                    total_item_commission = sum(float(c.get("commission", 0) or 0) for c in collaborators)
                    primary_staff = ", ".join(c["staff"] for c in collaborators if c.get("staff")) if collaborators else ""

                    # 单项目折扣/调价：记下原价和差额，单据上才能显示「这个项目原价多少、折了多少/调了多少」
                    orig_price = float(item.get("original_price") or item["price"])
                    item_discount = round(orig_price - float(item["price"]), 2)  # 正数=比原价少收(折扣/Deposit)，负数=比原价多收
                    price_adjusted = bool(item.get("price_adjusted"))
                    item_note = (item.get("note") or "").strip()[:100]
                    cursor.execute("""
                        INSERT INTO order_items (order_id, item_name, price, original_price, item_discount, price_adjusted, item_note, staff_name, commission) 
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
                    """, (order_id, item["name"], item["price"], orig_price, item_discount, price_adjusted, item_note, primary_staff, total_item_commission))
                    order_item_id = cursor.fetchone()["id"]

                    for c in collaborators:
                        if not c.get("staff"):
                            continue
                        cursor.execute("""
                            INSERT INTO order_item_staff (order_item_id, staff_name, commission_amount)
                            VALUES (%s, %s, %s)
                        """, (order_item_id, c["staff"], float(c.get("commission", 0) or 0)))

                # 邀请码（消费过的顾客自动有）+ 推荐奖励（朋友首单付款后给推荐人发 Credit，并检查 5 位 / 20 位里程碑）
                ensure_referral_code(cursor, cust_id)
                ref_msgs += process_referral_after_order(cursor, cust_id, order_id, total, pay_method, cfg)
                conn.commit()

        ref_msgs_html = "".join(f'<p style="color:#7c3aed;font-size:13px;margin:4px 0;">{escape(m)}</p>' for m in ref_msgs)
        return f"""
            <div style="max-width:500px;margin:50px auto;padding:20px;border:1px solid #ccc;font-family:sans-serif;border-radius:8px;background:#fff;">
                <h2 style="color:green;">收银成功凭证</h2>
                <hr>
                <p><strong>单号：</strong> {order_no}</p>
                <p><strong>时间：</strong> {current_time_str}</p>
                <p><strong>顾客：</strong> {name} ({phone})</p>
                <p><strong>金额：</strong> RM {total:.2f} ({pay_method})</p>
                {ref_msgs_html}
                <div style="margin-top:20px;display:flex;gap:10px;">
                    <a href="/admin/order/invoice/{order_id}" style="padding:10px 15px;background:#4f46e5;color:white;text-decoration:none;border-radius:6px;font-weight:bold;">📥 查看并下载收据</a>
                    <a href="/admin/order/whatsapp/{order_id}" target="_blank" style="padding:10px 15px;background:#25d366;color:white;text-decoration:none;border-radius:6px;font-weight:bold;">💬 发送 WhatsApp 单据</a>
                    <a href="/admin/pos" style="padding:10px 15px;background:#6b7280;color:white;text-decoration:none;border-radius:6px;font-weight:bold;">返回 POS</a>
                </div>
            </div>
        """
    except Exception as e:
        return f"结账发生错误: {str(e)}", 500

BOOKING_CALENDAR_TEMPLATE = """
<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Dew Hair Salon - Book an Appointment</title>
    <link rel="preconnect" href="https://fonts.googleapis.com">
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
    <script src="https://cdn.tailwindcss.com"></script>
    <style>
        body { font-family: 'Inter', sans-serif; }
        .step-badge { display:inline-flex; align-items:center; justify-content:center; width:26px; height:26px; border-radius:9999px; background:#4f46e5; color:white; font-weight:700; font-size:13px; }
    </style>
</head>
<body class="bg-gray-50 min-h-screen">
    <div class="max-w-2xl mx-auto p-4 md:p-8">
        <!-- Header -->
        <div class="text-center mb-6">
            <h1 class="text-2xl md:text-3xl font-extrabold text-gray-900">Dew Hair Salon</h1>
            <p class="text-sm text-gray-500 mt-1">Book your appointment online in under a minute</p>
            <p class="text-xs text-gray-400 mt-1">Open {{ open_time }} - {{ close_time }} (Malaysia time)</p>
        </div>

        {% if error %}
        <div class="mb-4 p-3 bg-red-50 border border-red-200 text-red-700 rounded-lg text-sm font-semibold">⚠️ {{ error }}</div>
        {% endif %}

        {% if ref_name %}
        <div class="mb-4 p-3 bg-purple-50 border border-purple-100 text-purple-700 rounded-lg text-sm font-semibold">🎁 {{ ref_name }} invited you to Dew Hair Salon — welcome!</div>
        {% endif %}

        <form action="/book" method="POST" id="bookingForm" class="space-y-5">
            <input type="hidden" name="ref_code" value="{{ ref_code or '' }}">

            <!-- Step 1: Service -->
            <div class="bg-white rounded-2xl shadow-sm border border-gray-100 p-5">
                <div class="flex items-center gap-2 mb-4">
                    <span class="step-badge">1</span>
                    <h2 class="font-bold text-gray-900">Choose a service</h2>
                </div>

                <input type="text" id="svc_search" oninput="filterServices()" placeholder="🔍 Search services..." class="w-full border border-gray-200 rounded-lg px-3 py-2 text-sm mb-3 focus:border-indigo-500 focus:outline-none">

                <div class="flex gap-2 overflow-x-auto pb-3 mb-1 border-b border-gray-100">
                    <button type="button" onclick="filterServices('__all__')" data-svc-cat-btn="__all__" class="svc-tab flex-shrink-0 px-3.5 py-1.5 rounded-full text-xs font-bold bg-indigo-600 text-white">All</button>
                    {% for c in booking_categories %}
                    <button type="button" onclick="filterServices('{{ c }}')" data-svc-cat-btn="{{ c }}" class="svc-tab flex-shrink-0 px-3.5 py-1.5 rounded-full text-xs font-bold bg-gray-100 text-gray-600 hover:bg-gray-200">{{ c }}</button>
                    {% endfor %}
                </div>

                <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 pt-3" id="svc_grid">
                    {% for item in services %}
                    <label class="svc-item group border-2 border-gray-100 rounded-xl p-3 cursor-pointer hover:border-indigo-400 has-[:checked]:border-indigo-600 has-[:checked]:bg-indigo-50 flex items-center justify-between transition" data-cat="{{ item.sub_category or item.category_type }}" data-name="{{ item.name|lower }}">
                        <div class="min-w-0">
                            <div class="font-semibold text-gray-900 truncate">{{ item.name }}</div>
                            <div class="text-xs text-gray-400">{{ item.sub_category or item.category_type }}{% if item.duration_display %} · {{ item.duration_display }}{% endif %}</div>
                        </div>
                        <div class="text-right flex items-center gap-2 flex-shrink-0">
                            <span class="text-indigo-600 font-bold text-sm">RM {{ "%.2f"|format(item.price) }}</span>
                            <input type="radio" name="service_id" value="{{ item.id }}" class="accent-indigo-600 w-4 h-4" required {% if loop.first %}checked{% endif %}>
                        </div>
                    </label>
                    {% endfor %}
                </div>
                <p id="svc_empty_hint" class="hidden text-center text-gray-400 text-sm py-6">No services match your search</p>
            </div>

            <!-- Step 2: Stylist -->
            <div class="bg-white rounded-2xl shadow-sm border border-gray-100 p-5">
                <div class="flex items-center gap-2 mb-4">
                    <span class="step-badge">2</span>
                    <h2 class="font-bold text-gray-900">Pick your stylist</h2>
                </div>
                <div class="grid grid-cols-3 gap-3">
                    {% for st in stylists %}
                    <label class="border-2 border-gray-100 rounded-xl p-3 text-center cursor-pointer hover:border-indigo-400 has-[:checked]:border-indigo-600 has-[:checked]:bg-indigo-50 transition">
                        <div class="w-9 h-9 mx-auto mb-1 rounded-full bg-indigo-100 text-indigo-600 font-bold flex items-center justify-center text-sm">{{ st.name[0] }}</div>
                        <div class="font-semibold text-gray-900 text-sm">{{ st.name }}</div>
                        <div class="text-[11px] text-gray-400 mb-1">{{ st.title }}</div>
                        <input type="radio" name="stylist" value="{{ st.name }} ({{ st.title }})" class="accent-indigo-600 w-4 h-4" required {% if loop.first %}checked{% endif %}>
                    </label>
                    {% endfor %}
                </div>
            </div>

            <!-- Step 3: Date -->
            <div class="bg-white rounded-2xl shadow-sm border border-gray-100 p-5">
                <div class="flex items-center justify-between mb-4">
                    <div class="flex items-center gap-2">
                        <span class="step-badge">3</span>
                        <h2 class="font-bold text-gray-900">Select a date</h2>
                    </div>
                    <input type="date" name="booking_date" id="booking_date" value="{{ selected_date }}" min="{{ today_str }}" max="{{ max_date }}" class="border border-gray-200 rounded-lg px-2 py-1.5 text-sm text-indigo-600 font-semibold" onchange="selectDateCard(this.value)">
                </div>
                <div class="flex gap-2 overflow-x-auto pb-1">
                    {% for d in date_strip %}
                    <div onclick="selectDateCard('{{ d.date_str }}')" class="date-card flex-shrink-0 w-20 p-2.5 rounded-xl border-2 text-center cursor-pointer transition {% if d.date_str == selected_date %}bg-indigo-600 text-white border-indigo-600 shadow-md font-bold{% else %}bg-white text-gray-700 border-gray-100 hover:border-indigo-300{% endif %}" data-date="{{ d.date_str }}">
                        <div class="text-[10px] opacity-80 uppercase tracking-wide">{{ d.weekday }}</div>
                        <div class="text-sm font-bold my-0.5">{{ d.display_date }}</div>
                        <div class="text-[9px] opacity-60">{{ d.year }}</div>
                    </div>
                    {% endfor %}
                </div>
            </div>

            <!-- Step 4: Time -->
            <div class="bg-white rounded-2xl shadow-sm border border-gray-100 p-5">
                <div class="flex items-center gap-2 mb-4">
                    <span class="step-badge">4</span>
                    <h2 class="font-bold text-gray-900">Pick a time slot</h2>
                </div>
                <div class="grid grid-cols-4 sm:grid-cols-6 gap-2 max-h-48 overflow-y-auto p-1">
                    {% for t in timeslots %}
                    <label class="border-2 border-gray-100 bg-white text-center py-2 rounded-lg cursor-pointer hover:border-indigo-400 has-[:checked]:bg-indigo-600 has-[:checked]:border-indigo-600 has-[:checked]:text-white transition text-sm font-medium">
                        <input type="radio" name="booking_time" value="{{ t }}" class="sr-only peer" required>
                        <span>{{ t }}</span>
                    </label>
                    {% endfor %}
                </div>
            </div>

            <!-- Step 5: Your details -->
            <div class="bg-white rounded-2xl shadow-sm border border-gray-100 p-5">
                <div class="flex items-center gap-2 mb-4">
                    <span class="step-badge">5</span>
                    <h2 class="font-bold text-gray-900">Your details</h2>
                </div>
                <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <div>
                        <label class="block text-xs font-semibold text-gray-500 mb-1">Full name</label>
                        <input type="text" name="customer_name" placeholder="e.g. Sarah Tan" class="w-full border border-gray-200 rounded-lg p-3 text-sm focus:border-indigo-500 focus:outline-none" required>
                    </div>
                    <div>
                        <label class="block text-xs font-semibold text-gray-500 mb-1">Phone number</label>
                        <input type="text" name="customer_phone" placeholder="e.g. 012-3456789" class="w-full border border-gray-200 rounded-lg p-3 text-sm focus:border-indigo-500 focus:outline-none" required>
                    </div>
                </div>
            </div>

            <button class="w-full bg-indigo-600 text-white font-bold py-4 rounded-xl text-base hover:bg-indigo-700 shadow-md shadow-indigo-200 transition">Confirm Booking</button>
        </form>
    </div>
    <script>
        let currentSvcCat = '__all__';
        function filterServices(cat) {
            if (cat !== undefined) currentSvcCat = cat;
            document.querySelectorAll('.svc-tab').forEach(btn => {
                const active = btn.getAttribute('data-svc-cat-btn') === currentSvcCat;
                btn.className = 'svc-tab flex-shrink-0 px-3.5 py-1.5 rounded-full text-xs font-bold ' + (active ? 'bg-indigo-600 text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200');
            });
            const query = document.getElementById('svc_search').value.trim().toLowerCase();
            let visibleCount = 0;
            let firstVisibleRadio = null;
            document.querySelectorAll('.svc-item').forEach(el => {
                const matchesCat = currentSvcCat === '__all__' || el.getAttribute('data-cat') === currentSvcCat;
                const matchesSearch = !query || el.getAttribute('data-name').includes(query);
                const show = matchesCat && matchesSearch;
                el.style.display = show ? '' : 'none';
                if (show) {
                    visibleCount++;
                    const radio = el.querySelector('input[type="radio"]');
                    if (!firstVisibleRadio) firstVisibleRadio = radio;
                }
            });
            document.getElementById('svc_empty_hint').classList.toggle('hidden', visibleCount > 0);
            // 如果当前选中的服务被筛选掉了，自动帮顾客选第一个可见的，避免提交时选到隐藏项
            const checkedRadio = document.querySelector('input[name="service_id"]:checked');
            if (checkedRadio && checkedRadio.closest('.svc-item').style.display === 'none' && firstVisibleRadio) {
                firstVisibleRadio.checked = true;
            }
        }
        function selectDateCard(dateStr) {
            document.getElementById('booking_date').value = dateStr;
            document.querySelectorAll('.date-card').forEach(card => {
                if(card.getAttribute('data-date') === dateStr) {
                    card.classList.add('bg-indigo-600', 'text-white', 'border-indigo-600', 'shadow-md', 'font-bold');
                    card.classList.remove('bg-white', 'text-gray-700', 'border-gray-100');
                } else {
                    card.classList.remove('bg-indigo-600', 'text-white', 'border-indigo-600', 'shadow-md', 'font-bold');
                    card.classList.add('bg-white', 'text-gray-700', 'border-gray-100');
                }
            });
        }
    </script>
</body>
</html>
"""

@app.route("/healthz")
def healthz():
    """极速保活入口：不查数据库、不渲染页面，只返回 ok + 版本号。给 cron-job.org 这类定时访问服务用，
    也方便部署后直接打开这个网址确认是不是真的换上了最新代码（版本号对不对）。"""
    return f"ok - {APP_BUILD_VERSION}", 200

@app.route("/", methods=["GET"])
def index():
    selected_date = request.args.get("date", get_current_date())
    today_str = get_current_date()
    date_strip = []
    base_dt = datetime.strptime(selected_date, "%Y-%m-%d")
    start_loop = base_dt - timedelta(days=2)
    
    with get_db() as conn:
        with conn.cursor() as cursor:
            for i in range(10):
                d = start_loop + timedelta(days=i)
                d_str = d.strftime("%Y-%m-%d")
                wd_map = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
                wd_str = wd_map[d.weekday()]
                if d_str == today_str: wd_str = "Today"
                date_strip.append({"date_str": d_str, "display_date": d.strftime("%m-%d"), "year": d.strftime("%Y"), "weekday": wd_str})
                
            cursor.execute("SELECT * FROM services WHERE category_type != 'Packages' AND COALESCE(bookable_online, TRUE) = TRUE AND COALESCE(is_active, TRUE) = TRUE ORDER BY sub_category, name")
            services = cursor.fetchall()
            for s in services:
                s["duration_display"] = format_duration(s["duration"])
            booking_categories = []
            seen_cat = set()
            for s in services:
                c = s["sub_category"] or s["category_type"]
                if c not in seen_cat:
                    seen_cat.add(c)
                    booking_categories.append(c)
            cursor.execute("SELECT * FROM stylists")
            stylists = cursor.fetchall()
            
    open_time_str = get_setting("open_time", "10:00")
    close_time_str = get_setting("close_time", "20:00")
    slot_interval_min = get_int_setting("slot_interval_minutes", 30, minimum=5)
    max_advance_days = get_int_setting("max_advance_days", 30, minimum=1)
    max_date_str = (datetime.now(MY_TZ) + timedelta(days=max_advance_days)).strftime("%Y-%m-%d")
    timeslots = []
    st = datetime.strptime(open_time_str, "%H:%M")
    et = datetime.strptime(close_time_str, "%H:%M")
    while st <= et:
        timeslots.append(st.strftime("%H:%M"))
        st += timedelta(minutes=slot_interval_min)
        
    ref_code = (request.args.get("ref") or session.get("ref_code") or "").strip().upper()
    ref_name = None
    if ref_code:
        with get_db() as conn:
            with conn.cursor() as cursor:
                cursor.execute("SELECT name FROM customers WHERE referral_code = %s", (ref_code,))
                rrow = cursor.fetchone()
        if rrow:
            ref_name = (rrow["name"] or "").split(" ")[0] or None
        else:
            ref_code = ""
    error = request.args.get("error")
    return render_template_string(BOOKING_CALENDAR_TEMPLATE, services=services, stylists=stylists, date_strip=date_strip, selected_date=selected_date, today_str=today_str, open_time=open_time_str, close_time=close_time_str, timeslots=timeslots, error=error, max_date=max_date_str, booking_categories=booking_categories, ref_code=ref_code, ref_name=ref_name)

@app.route("/book", methods=["POST"])
def book_appointment():
    service_id = request.form.get("service_id")
    stylist = request.form.get("stylist")
    b_date = request.form.get("booking_date")
    b_time = request.form.get("booking_time")
    c_name = request.form.get("customer_name")
    c_phone = request.form.get("customer_phone")

    # 先把要用到的设置都读出来，避免在下面的数据库事务进行到一半时再嵌套开连接
    closed_wd = get_setting("closed_weekdays", "1")
    max_advance_days = get_int_setting("max_advance_days", 30, minimum=1)
    buffer_minutes = get_int_setting("buffer_minutes", 0, minimum=0)
    close_time_str = get_setting("close_time", "20:00")
    
    with get_db() as conn:
        with conn.cursor() as cursor:
            # 校验休息日
            cursor.execute("SELECT * FROM holidays WHERE date_str = %s", (b_date,))
            if cursor.fetchone():
                return redirect(url_for("index", date=b_date, error="We're closed on this date. Please pick another day."))
            
            dt_obj = datetime.strptime(b_date, "%Y-%m-%d")
            if closed_wd != '-1' and dt_obj.weekday() == int(closed_wd):
                return redirect(url_for("index", date=b_date, error="We're closed on this day of the week. Please pick another day."))

            if dt_obj.date() > (datetime.now(MY_TZ).date() + timedelta(days=max_advance_days)):
                return redirect(url_for("index", date=b_date, error=f"Bookings can only be made up to {max_advance_days} days in advance."))
                
            cursor.execute("SELECT duration, name FROM services WHERE id = %s", (service_id,))
            srv = cursor.fetchone()
            duration = srv["duration"] if srv else 30
            service_name = srv["name"] if srv else "Unknown service"
            
            start_dt = datetime.strptime(f"{b_date} {b_time}", "%Y-%m-%d %H:%M")
            end_dt = start_dt + timedelta(minutes=duration)
            start_str = start_dt.strftime("%Y-%m-%d %H:%M")
            end_str = end_dt.strftime("%Y-%m-%d %H:%M")

            # 检查该发型师这个时间段是否已被预约（含缓冲时间）
            if find_conflicting_appointment(cursor, stylist, start_str, end_str, buffer_minutes=buffer_minutes):
                return redirect(url_for("index", date=b_date, error="This stylist already has a booking at that time. Please choose another time or stylist."))
            
            cursor.execute("SELECT id, token FROM customers WHERE phone = %s", (c_phone,))
            cust = cursor.fetchone()
            if not cust:
                token = secrets.token_hex(8)
                cursor.execute("INSERT INTO customers (name, phone, token) VALUES (%s, %s, %s) RETURNING id, token", (c_name, c_phone, token))
                res = cursor.fetchone()
                cust_id = res["id"]
                cust_token = res["token"]
            else:
                cust_id = cust["id"]
                cust_token = cust["token"]
                
            ref_code_form = (request.form.get("ref_code") or session.get("ref_code") or "").strip()
            if ref_code_form:
                link_referral(cursor, cust_id, ref_code_form)  # 只有新客才会记录；老客 / 无效邀请码会被自动忽略
            cursor.execute("INSERT INTO appointments (customer_id, service_id, stylist, start_time, end_time) VALUES (%s, %s, %s, %s, %s) RETURNING id", (cust_id, service_id, stylist, start_str, end_str))
            app_id = cursor.fetchone()["id"]
            conn.commit()

    notify_new_booking(
        f"🔔 New Booking!\n👤 {c_name} ({c_phone})\n💇 {service_name}\n💈 {stylist}\n🕐 {start_str} - {end_str.split(' ')[1]}"
    )
    return redirect(url_for("customer_portal", token=cust_token))

@app.route("/customer/<token>")
def customer_portal(token):
    sweep_and_commit()
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("SELECT * FROM customers WHERE token = %s", (token,))
            cust = cursor.fetchone()
            if not cust: return "Member page not found or invalid link", 404
            
            cursor.execute("""
                SELECT a.*, s.name as service_name, s.price FROM appointments a 
                JOIN services s ON a.service_id = s.id 
                WHERE a.customer_id = %s ORDER BY a.start_time DESC
            """, (cust["id"],))
            appointments = cursor.fetchall()
            
            cursor.execute("""
                SELECT o.*, i.item_name, i.price FROM orders o 
                LEFT JOIN order_items i ON o.id = i.order_id 
                WHERE o.customer_id = %s ORDER BY o.created_at DESC
            """, (cust["id"],))
            orders = cursor.fetchall()

            # 即将过期的 Credit + 邀请朋友（只有消费过的顾客才有邀请码）
            cfg = load_ref_settings(cursor)
            ensure_referral_code(cursor, cust["id"])
            cursor.execute("""
                SELECT remaining, expires_at FROM credit_lots
                WHERE customer_id = %s AND remaining > 0.004 AND expires_at IS NOT NULL
                ORDER BY expires_at ASC, id ASC
            """, (cust["id"],))
            expiring_lots = cursor.fetchall()
            ref = referral_overview(cursor, cust["id"], cfg)
            conn.commit()

    ref_link = (request.host_url.rstrip('/') + "/r/" + ref["code"]) if ref["code"] else ""
    share_text = f"Hi! I love Dew Hair Salon 💇 Book through my link: {ref_link}" if ref_link else ""
    wa_share_url = "https://api.whatsapp.com/send?text=" + urllib.parse.quote(share_text) if ref_link else ""
            
    return render_template_string("""
        <!DOCTYPE html>
        <html lang="en">
        <head>
            <meta charset="UTF-8">
            <meta name="viewport" content="width=device-width, initial-scale=1.0">
            <title>{{ cust.name }}'s Member Center - Dew Hair Salon</title>
            <link rel="preconnect" href="https://fonts.googleapis.com">
            <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700;800&display=swap" rel="stylesheet">
            <script src="https://cdn.tailwindcss.com"></script>
            <style>body { font-family: 'Inter', sans-serif; }</style>
        </head>
        <body class="bg-gray-50 min-h-screen p-4 md:p-8">
            <div class="max-w-2xl mx-auto space-y-5">
                <div class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
                    <div class="flex justify-between items-center">
                        <div>
                            <h1 class="text-xl font-extrabold text-gray-900">✨ Welcome, {{ cust.name }}</h1>
                            <p class="text-sm text-gray-400">{{ cust.phone }}</p>
                        </div>
                        <div class="text-right">
                            <div class="text-xs text-gray-400">Credit Balance</div>
                            <div class="text-xl font-bold text-green-600">RM {{ "%.2f"|format(cust.credits) }}</div>
                        </div>
                    </div>
                    {% if expiring_lots %}
                    <div class="mt-4 pt-3 border-t border-gray-100 space-y-1">
                        {% for l in expiring_lots %}
                        <div class="text-xs text-amber-700 bg-amber-50 rounded-lg px-3 py-1.5">⏰ RM {{ "%.2f"|format(l.remaining) }} of your Credit expires on <b>{{ l.expires_at }}</b></div>
                        {% endfor %}
                    </div>
                    {% endif %}
                </div>

                {% if ref.enabled %}
                <div class="bg-white p-6 rounded-2xl shadow-sm border border-purple-100">
                    <h2 class="font-bold text-gray-900 mb-1">🎁 Refer a Friend</h2>
                    {% if ref.code %}
                    <p class="text-xs text-gray-500 mb-3">Earn <b>RM{{ "%g"|format(ref.reward_amt) }} Credit</b> (valid {{ ref.reward_months }} months) when your friend makes their 1st payment.</p>
                    <div class="flex gap-2 mb-3">
                        <input id="refLink" type="text" readonly value="{{ ref_link }}" class="flex-grow border border-gray-200 rounded-lg px-3 py-2 text-xs text-gray-600 bg-gray-50">
                        <button type="button" onclick="copyRefLink()" id="copyBtn" class="bg-gray-100 text-gray-700 px-3 py-2 rounded-lg text-xs font-bold hover:bg-gray-200">Copy</button>
                    </div>
                    <a href="{{ wa_share_url }}" target="_blank" class="block text-center bg-green-600 text-white font-bold py-2.5 rounded-xl text-sm hover:bg-green-700 mb-4">💬 Share on WhatsApp</a>

                    <div class="bg-purple-50 rounded-xl p-4 text-xs text-gray-700 space-y-2">
                        <div class="font-bold text-purple-800 text-sm">Your progress</div>
                        <div>Friends joined: <b>{{ ref.joined }}</b>{% if ref.pending %} · {{ ref.pending }} waiting for their 1st visit{% endif %}</div>
                        <div>🏆 {{ ref.need5 }} friends spending RM{{ "%g"|format(ref.min5) }}+: <b>{{ ref.q5 }}/{{ ref.need5 }}</b> → extra RM{{ "%g"|format(ref.amt5) }}</div>
                        <div>🏆 {{ ref.need20 }} friends spending RM{{ "%g"|format(ref.min20) }}+: <b>{{ ref.q20 }}/{{ ref.need20 }}</b> → extra RM{{ "%g"|format(ref.amt20) }}</div>
                        {% if ref.cycle_end %}<div class="text-gray-400">Progress resets on {{ ref.cycle_end }}</div>{% endif %}
                    </div>
                    {% if ref.friends %}
                    <div class="mt-3 space-y-1">
                        {% for f in ref.friends %}
                        <div class="flex justify-between text-xs text-gray-600"><span>{{ f.masked }}</span><span>{% if f.status == 'REWARDED' %}✅ Joined{% elif f.status == 'PENDING' %}⏳ Waiting for 1st visit{% else %}—{% endif %}</span></div>
                        {% endfor %}
                    </div>
                    {% endif %}
                    {% else %}
                    <p class="text-sm text-gray-500">Your personal invite link will appear here after your first visit. Refer friends and earn Credit! 💚</p>
                    {% endif %}
                </div>
                {% endif %}

                <div class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
                    <h2 class="font-bold text-gray-900 mb-3">📅 My Appointments</h2>
                    <div class="space-y-2">
                        {% for a in appointments %}
                        <div class="border border-gray-100 p-3.5 rounded-xl flex justify-between items-center bg-gray-50">
                            <div>
                                <div class="font-semibold text-indigo-600 text-sm">{{ a.service_name }}</div>
                                <div class="text-xs text-gray-500">{{ a.start_time }} - {{ a.end_time.split()[1] }}</div>
                                <div class="text-xs text-gray-400">Stylist: {{ a.stylist }}</div>
                            </div>
                            <div class="text-right">
                                <span class="bg-green-100 text-green-700 px-2.5 py-1 rounded-full text-[11px] font-bold">{{ a.status }}</span>
                                {% if a.status == 'CONFIRMED' and a.start_time > now_str %}
                                <div class="mt-1.5">
                                    <a href="/appointment/cancel/{{ token }}/{{ a.id }}" onclick="return confirm('Cancel this appointment?')" class="text-red-500 text-[11px] font-bold hover:text-red-700">Cancel</a>
                                </div>
                                {% endif %}
                            </div>
                        </div>
                        {% else %}
                        <p class="text-gray-400 text-sm">No appointments yet</p>
                        {% endfor %}
                    </div>
                </div>
                <div class="text-center">
                    <a href="/" class="text-indigo-600 text-sm font-semibold hover:underline">+ Book a new appointment</a>
                </div>

                <div class="bg-white p-6 rounded-2xl shadow-sm border border-gray-100">
                    <h2 class="font-bold text-gray-900 mb-3">🧾 Purchase History</h2>
                    <table class="w-full text-left text-sm">
                        <thead><tr class="border-b border-gray-100 text-gray-500 text-xs"><th class="p-2">Order No</th><th class="p-2">Date</th><th class="p-2">Item</th><th class="p-2">Amount</th><th class="p-2">Payment</th></tr></thead>
                        <tbody>
                            {% for o in orders %}
                            <tr class="border-b border-gray-50 {% if o.status == 'VOID' %}line-through text-gray-400 bg-red-50{% endif %}">
                                <td class="p-2 font-semibold">{{ o.order_no }}</td>
                                <td class="p-2">{{ o.created_at }}</td>
                                <td class="p-2">{{ o.item_name }}</td>
                                <td class="p-2 font-semibold">RM {{ "%.2f"|format(o.price) }}</td>
                                <td class="p-2">{{ 'Voided' if o.status == 'VOID' else o.payment_details }}</td>
                            </tr>
                            {% else %}
                            <tr><td colspan="5" class="p-3 text-gray-400">No orders yet</td></tr>
                            {% endfor %}
                        </tbody>
                    </table>
                </div>
            </div>
            <script>
                function copyRefLink() {
                    const el = document.getElementById('refLink');
                    el.select();
                    try { navigator.clipboard.writeText(el.value); } catch (e) { document.execCommand('copy'); }
                    const b = document.getElementById('copyBtn');
                    b.innerText = 'Copied ✓';
                    setTimeout(() => { b.innerText = 'Copy'; }, 1500);
                }
            </script>
        </body>
        </html>
    """, cust=cust, appointments=appointments, orders=orders, now_str=datetime.now(MY_TZ).strftime("%Y-%m-%d %H:%M"), token=token,
       expiring_lots=expiring_lots, ref=ref, ref_link=ref_link, wa_share_url=wa_share_url)

@app.route("/appointment/cancel/<token>/<int:appointment_id>")
def customer_cancel_appointment(token, appointment_id):
    """顾客在会员中心自助取消自己的预约（需要 token 与预约的顾客匹配才允许）"""
    with get_db() as conn:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT a.id FROM appointments a
                JOIN customers c ON a.customer_id = c.id
                WHERE a.id = %s AND c.token = %s AND a.status = 'CONFIRMED'
            """, (appointment_id, token))
            appt = cursor.fetchone()
            if appt:
                cursor.execute("UPDATE appointments SET status = 'CANCELLED' WHERE id = %s", (appointment_id,))
                conn.commit()
    return redirect(url_for("customer_portal", token=token))

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
