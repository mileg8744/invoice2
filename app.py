from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from functools import wraps
from io import BytesIO, StringIO
from pathlib import Path
import csv
import json
import logging
import re
import sqlite3
import zipfile

from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask.json.provider import DefaultJSONProvider
from openpyxl import Workbook, load_workbook
from sqlalchemy import create_engine, func, inspect, or_
from sqlalchemy.orm import class_mapper, object_session, scoped_session, sessionmaker
from werkzeug.security import check_password_hash, generate_password_hash
from PIL import Image
from werkzeug.utils import secure_filename

from config import Config, ENTITY_CODES_XLSX, INSTANCE_DIR, PDF_DIR, STAMP_PATH, STATIC_DIR, UPLOAD_DIR
from i18n import translate
from mailer import (
    draft_mail_content,
    hq_copy_emails,
    mail_placeholder_help,
    parse_emails,
    send_combined_pdf_email,
    send_invoice_email,
    send_test_email,
)
from smtp_mail import mail_from_address, smtp_configured
from models import AuditLog, Base, Invoice, InvoiceItem, Subsidiary, Training, User, utcnow
from pdf_invoice import generate_invoice_pdf, merge_pdf_files
from ppt_invoice import generate_invoice_ppt, pdf_bytes_to_pptx
from regions import REGIONS, apply_region, resolve_region
from entity_types import ENTITY_TYPES, entity_type_label, resolve_entity_type
from seed import seed_if_empty
from hq_settings import load_hq_settings, save_hq_settings
from periods import load_declared_periods
from corporation_master import (
    MASTER_JSON,
    contact_emails,
    country_filter_choices,
    emails_from_text,
    emails_to_text,
    ensure_login_user,
    entity_mail_recipients,
    freeze_issued_parties,
    hr_emails,
    import_master_json,
    invoice_party,
    mark_duplicate_codes,
    snapshot_invoice_party,
    split_email_roles,
)

STATUS_ORDER = ["draft", "issued", "acknowledged", "paid"]
MONEY_CENTS = Decimal("0.01")


def format_krw(v) -> str:
    try:
        d = Decimal(str(v if v is not None else 0)).quantize(MONEY_CENTS, rounding=ROUND_HALF_UP)
    except Exception:
        return "0"
    if d == d.to_integral():
        return f"{int(d):,}"
    return f"{d:,.2f}"


class DecimalJSONProvider(DefaultJSONProvider):
    def default(self, o):
        if isinstance(o, Decimal):
            return format(o.quantize(MONEY_CENTS, rounding=ROUND_HALF_UP), "f")
        return super().default(o)


def create_app():
    app = Flask(__name__)
    app.json_provider_class = DecimalJSONProvider
    app.json = DecimalJSONProvider(app)
    app.config.from_object(Config)
    mail_log = logging.getLogger("pgu.mail")
    mail_log.setLevel(logging.INFO)
    if not mail_log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        mail_log.addHandler(handler)
    INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    (STATIC_DIR / "img").mkdir(parents=True, exist_ok=True)
    load_hq_settings()

    db_uri = Config.SQLALCHEMY_DATABASE_URI
    engine_kwargs = {"echo": False, "future": True}
    if db_uri.startswith("postgresql"):
        engine_kwargs.update(pool_pre_ping=True)
    elif db_uri.startswith("sqlite"):
        engine_kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(db_uri, **engine_kwargs)
    Session = scoped_session(sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False))
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        inspector = inspect(conn)
        table_names = set(inspector.get_table_names())
        if "invoice_items" in table_names:
            item_cols = {c["name"] for c in inspector.get_columns("invoice_items")}
            for name, ddl in [
                ("training_id", "ALTER TABLE invoice_items ADD COLUMN training_id INTEGER"),
                ("learners", "ALTER TABLE invoice_items ADD COLUMN learners TEXT DEFAULT ''"),
                ("instructor", "ALTER TABLE invoice_items ADD COLUMN instructor VARCHAR(100) DEFAULT ''"),
                ("period_start", "ALTER TABLE invoice_items ADD COLUMN period_start DATE"),
                ("period_end", "ALTER TABLE invoice_items ADD COLUMN period_end DATE"),
                ("learner_roster", "ALTER TABLE invoice_items ADD COLUMN learner_roster TEXT DEFAULT ''"),
            ]:
                if name not in item_cols:
                    conn.exec_driver_sql(ddl)
        if "trainings" in table_names:
            train_cols = {c["name"] for c in inspector.get_columns("trainings")}
            if "learners" not in train_cols:
                conn.exec_driver_sql("ALTER TABLE trainings ADD COLUMN learners TEXT DEFAULT ''")
            if "learner_count" not in train_cols:
                conn.exec_driver_sql("ALTER TABLE trainings ADD COLUMN learner_count INTEGER DEFAULT 0")
            if "session_no" not in train_cols:
                conn.exec_driver_sql("ALTER TABLE trainings ADD COLUMN session_no INTEGER DEFAULT 0")
            if "title_en" not in train_cols:
                conn.exec_driver_sql("ALTER TABLE trainings ADD COLUMN title_en VARCHAR(300) DEFAULT ''")
                conn.exec_driver_sql("UPDATE trainings SET title_en = title WHERE title_en IS NULL OR title_en = ''")
        if "subsidiaries" in table_names:
            sub_cols = {c["name"] for c in inspector.get_columns("subsidiaries")}
            if "notes" not in sub_cols:
                conn.exec_driver_sql("ALTER TABLE subsidiaries ADD COLUMN notes TEXT DEFAULT ''")
            if "entity_type" not in sub_cols:
                conn.exec_driver_sql("ALTER TABLE subsidiaries ADD COLUMN entity_type VARCHAR(80) DEFAULT ''")
            if "list_no" not in sub_cols:
                conn.exec_driver_sql("ALTER TABLE subsidiaries ADD COLUMN list_no INTEGER")
            if "company" not in sub_cols:
                conn.exec_driver_sql("ALTER TABLE subsidiaries ADD COLUMN company VARCHAR(80) DEFAULT ''")
            if "hr_emails" not in sub_cols:
                conn.exec_driver_sql("ALTER TABLE subsidiaries ADD COLUMN hr_emails TEXT DEFAULT ''")
            if "needs_review" not in sub_cols:
                conn.exec_driver_sql("ALTER TABLE subsidiaries ADD COLUMN needs_review BOOLEAN DEFAULT FALSE")
            try:
                for uq in inspector.get_unique_constraints("subsidiaries"):
                    cols = list(uq.get("column_names") or [])
                    if cols == ["code"] and uq.get("name"):
                        conn.exec_driver_sql(f'ALTER TABLE subsidiaries DROP CONSTRAINT IF EXISTS "{uq["name"]}"')
                for idx in inspector.get_indexes("subsidiaries"):
                    cols = list(idx.get("column_names") or [])
                    if idx.get("unique") and cols == ["code"] and idx.get("name"):
                        conn.exec_driver_sql(f'DROP INDEX IF EXISTS "{idx["name"]}"')
                        conn.exec_driver_sql(
                            "CREATE INDEX IF NOT EXISTS ix_subsidiaries_code ON subsidiaries (code)"
                        )
            except Exception:
                pass
        if "invoices" in table_names:
            inv_cols = {c["name"] for c in inspector.get_columns("invoices")}
            if "billed_name" not in inv_cols:
                conn.exec_driver_sql("ALTER TABLE invoices ADD COLUMN billed_name VARCHAR(200) DEFAULT ''")
            if "billed_address" not in inv_cols:
                conn.exec_driver_sql("ALTER TABLE invoices ADD COLUMN billed_address TEXT DEFAULT ''")
            if "billed_code" not in inv_cols:
                conn.exec_driver_sql("ALTER TABLE invoices ADD COLUMN billed_code VARCHAR(20) DEFAULT ''")

    with Session() as db:
        seed_if_empty(db)
        for sub in db.query(Subsidiary).all():
            apply_region(sub)
        freeze_issued_parties(db)
        mark_duplicate_codes(db)
        db.commit()

    def db_session():
        return Session()

    @app.teardown_appcontext
    def shutdown_session(exception=None):
        Session.remove()

    def t(key):
        return translate(session.get("lang", "ko"), key)

    def current_user():
        uid = session.get("user_id")
        if not uid:
            return None
        if getattr(g, "_user", None) and g._user.id == uid:
            return g._user
        db = Session()
        user = db.get(User, uid)
        g._user = user
        return user

    def log_action(db, entity_type, entity_id, action, details=""):
        user = current_user()
        db.add(
            AuditLog(
                entity_type=entity_type,
                entity_id=str(entity_id or ""),
                action=action,
                username=user.username if user else "",
                details=details,
            )
        )

    MAIL_LOG_ACTIONS = {
        "issue": ("SEND", "SEND_FAIL"),
        "remind": ("REMIND", "REMIND_FAIL"),
        "resend": ("RESEND", "RESEND_FAIL"),
        "hq": ("HQ_COPY", "HQ_COPY_FAIL"),
    }

    def mail_audit_detail(mail, row=None):
        parts = []
        if row is not None:
            sub = getattr(row, "subsidiary", None)
            code = (getattr(sub, "code", None) or getattr(row, "billed_code", None) or "").strip()
            name = (
                (getattr(row, "billed_name", None) or "").strip()
                or (getattr(sub, "name_en", None) or "").strip()
                or (getattr(sub, "name_ko", None) or "").strip()
            )
            if code:
                parts.append(f"entity={code}")
            if name:
                parts.append(f"name={name}")
        parts.append(mail_log_detail(mail))
        if mail.get("ok"):
            parts.append("result=ok")
        else:
            parts.append(f"result={mail.get('error') or 'fail'}")
        return "; ".join(parts)

    def log_invoice_mail(db, row, kind, mail):
        ok_action, fail_action = MAIL_LOG_ACTIONS.get(kind, ("SEND", "SEND_FAIL"))
        log_action(
            db,
            "invoice",
            row.invoice_no,
            ok_action if mail.get("ok") else fail_action,
            mail_audit_detail(mail, row),
        )

    def audit_action_label(action):
        key = f"log_{str(action or '').lower()}"
        label = t(key)
        return label if label != key else (action or "")

    def login_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            if not current_user():
                flash(t("need_login"), "warning")
                return redirect(url_for("login"))
            return fn(*args, **kwargs)

        return wrapper

    def home_endpoint(user=None):
        u = user or current_user()
        return "dashboard" if u and u.role == "admin" else "invoices"

    def admin_required(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            user = current_user()
            if not user:
                return redirect(url_for("login"))
            if user.role != "admin":
                flash(t("no_permission"), "danger")
                return redirect(url_for(home_endpoint(user)))
            return fn(*args, **kwargs)

        return wrapper

    @app.context_processor
    def inject_globals():
        user = current_user()
        lang = session.get("lang", "ko")
        try:
            mail_live = smtp_configured()
            mail_from = mail_from_address()
        except Exception:
            mail_live = False
            mail_from = ""
        return {
            "t": t,
            "lang": lang,
            "current_user": user,
            "today": date.today().strftime("%Y-%m-%d"),
            "status_label": lambda s: t(f"status_{s}") if s else "",
            "entity_types": ENTITY_TYPES,
            "entity_type_label": entity_type_label,
            "hq_copy_email": Config.HQ_COPY_EMAIL,
            "mail_live": mail_live,
            "mail_from": mail_from,
            "audit_action_label": audit_action_label,
            "invoice_show_bank": bool(getattr(Config, "INVOICE_SHOW_BANK", True)),
            "show_krw": bool(user and user.role == "admin"),
        }

    @app.template_filter("krw")
    def krw_filter(v):
        return format_krw(v)

    @app.template_filter("fx")
    def fx_filter(v):
        try:
            return f"{float(v):,.2f}"
        except (TypeError, ValueError):
            return "0.00"

    @app.template_filter("rate")
    def rate_filter(v):
        try:
            return f"{float(v):,.2f}"
        except (TypeError, ValueError):
            return "0.00"

    @app.template_filter("ymd")
    def ymd_filter(v):
        if not v:
            return "-"
        if hasattr(v, "strftime"):
            return v.strftime("%Y-%m-%d")
        return str(v)[:10]

    @app.template_filter("dt")
    def dt_filter(v):
        if not v:
            return "-"
        if hasattr(v, "strftime"):
            return v.strftime("%Y-%m-%d %H:%M")
        return str(v)[:16]

    @app.before_request
    def before():
        session.setdefault("lang", "ko")
        if request.endpoint in (
            "login",
            "logout",
            "lang",
            "static",
            "change_password",
        ) or (request.endpoint or "").startswith("static"):
            return None
        user = current_user()
        if user and user.must_change_password and request.endpoint != "change_password":
            return redirect(url_for("change_password"))
        return None

    # ---------- helpers ----------
    def half_from_date(d: date) -> int:
        if not d:
            return 0
        return 1 if d.month <= 6 else 2

    def parse_period_pair(year, half):
        try:
            year = int(year)
            half = int(half)
        except (TypeError, ValueError):
            abort(404)
        if year < 2000 or year > 2100 or half not in (1, 2):
            abort(404)
        return year, half

    def half_bounds(year, half):
        if half == 1:
            return date(year, 1, 1), date(year, 6, 30)
        return date(year, 7, 1), date(year, 12, 31)

    def default_dates_for_half(year, half):
        start, end = half_bounds(year, half)
        today = date.today()
        if start <= today <= end:
            return today, today
        return start, start

    def period_label(year, half):
        return t("period_title").replace("{year}", str(year)).replace("{half}", t(f"half_{half}_short"))

    def invoice_list_url(row, **kwargs):
        if row and getattr(row, "year", 0) and getattr(row, "half", 0) in (1, 2):
            return url_for("invoices_period", year=row.year, half=row.half, **kwargs)
        return url_for("invoices", **kwargs)

    def request_year_half():
        year = request.form.get("year", type=int) or request.args.get("year", type=int)
        half = request.form.get("half", type=int) or request.args.get("half", type=int)
        if year and half in (1, 2):
            return year, half
        found = re.search(r"/invoices/(\d{4})/h([12])(?:[/?#]|$)", request.referrer or "")
        if found:
            return int(found.group(1)), int(found.group(2))
        return None, None

    def period_hidden_fields():
        hidden = {}
        year, half = request_year_half()
        if year and half in (1, 2):
            hidden["year"] = year
            hidden["half"] = half
        nxt = (request.form.get("next") or request.args.get("next") or "").strip()
        if nxt:
            hidden["next"] = nxt
        return hidden

    def invoices_return_url():
        nxt = (request.form.get("next") or request.args.get("next") or "").strip()
        year, half = request_year_half()
        args = request.args.to_dict(flat=True)
        args.pop("year", None)
        args.pop("half", None)
        args.pop("next", None)
        if nxt == "collections":
            col = request.args.to_dict(flat=True)
            col.pop("next", None)
            if year and not col.get("year"):
                col["year"] = year
            if half and not col.get("half"):
                col["half"] = half
            return url_for("collections", **col)
        if year and half in (1, 2):
            return url_for("invoices_period", year=year, half=half, **args)
        return url_for("invoices", **args)

    def period_ctx(year, half, kind):
        year, half = parse_period_pair(year, half)
        label = period_label(year, half)
        admin = current_user() and current_user().role == "admin"
        if kind == "trainings":
            hub_url = url_for("trainings")
            other_url = url_for("invoices_period", year=year, half=half) if admin else None
            other_label = t("period_goto_invoices")
            page_label = t("trainings")
        else:
            hub_url = url_for("invoices")
            other_url = url_for("trainings_period", year=year, half=half) if admin else None
            other_label = t("period_goto_trainings")
            page_label = t("invoices") if (current_user() and current_user().role == "admin") else t("inbox")
        return {
            "period": {"year": year, "half": half, "label": label},
            "hub_url": hub_url,
            "other_url": other_url,
            "other_label": other_label,
            "page_label": page_label,
        }

    def training_in_period(row, year, half):
        start = getattr(row, "start_date", None)
        return bool(start and start.year == year and half_from_date(start) == half)

    @app.context_processor
    def inject_period_helpers():
        return {"invoice_list_url": invoice_list_url, "period_label": period_label}

    SESSION_RE = re.compile(r"(\d+)\s*차")

    def infer_session(*texts):
        for text in texts:
            found = SESSION_RE.search(str(text or ""))
            if found:
                return max(int(found.group(1)), 0)
        return 0

    def training_session(row):
        n = int(getattr(row, "session_no", 0) or 0)
        if n:
            return n
        return infer_session(getattr(row, "title", ""), getattr(row, "title_en", ""))

    def next_invoice_no(db, year: int, half: int):
        last = (
            db.query(func.max(Invoice.seq))
            .filter(Invoice.year == year, Invoice.half == half)
            .scalar()
        )
        seq = int(last or 0) + 1
        return f"PGU-{year}-{half:02d}-{seq:03d}", seq

    def money_fx(amount_krw: int, rate: float) -> Decimal:
        if not rate:
            return Decimal("0.00")
        val = Decimal(str(amount_krw)) / Decimal(str(rate))
        return val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @app.context_processor
    def inject_money():
        return {"money_fx": money_fx}

    def allowed_file(filename: str) -> bool:
        return "." in filename and filename.rsplit(".", 1)[1].lower() in {"csv", "xlsx", "xls"}

    def allowed_stamp(filename: str) -> bool:
        return "." in filename and filename.rsplit(".", 1)[1].lower() in {"png", "jpg", "jpeg", "webp", "gif"}

    def load_table(file_storage):
        name = secure_filename(file_storage.filename or "")
        ext = name.rsplit(".", 1)[-1].lower()
        data = file_storage.read()
        if ext == "csv":
            text = data.decode("utf-8-sig")
            reader = csv.DictReader(text.splitlines())
            return [dict(row) for row in reader]
        bio = BytesIO(data)
        wb = load_workbook(bio, data_only=True)
        ws = wb.active
        rows = list(ws.iter_rows(values_only=True))
        if not rows:
            return []
        headers = [str(h).strip() if h is not None else "" for h in rows[0]]
        out = []
        for row in rows[1:]:
            if not row or all(c is None or str(c).strip() == "" for c in row):
                continue
            item = {}
            for i, h in enumerate(headers):
                if not h:
                    continue
                val = row[i] if i < len(row) else None
                item[h] = val
            out.append(item)
        return out

    def norm_key(row: dict, *keys):
        mapping = {str(k).strip().lower(): v for k, v in row.items()}
        for key in keys:
            k = key.lower()
            if k in mapping and mapping[k] not in (None, ""):
                return mapping[k]
        return ""

    def parse_period(raw, start=None, end=None):
        if start and end:
            return _as_date(start), _as_date(end)
        text = str(raw or "").strip()
        parts = re.split(r"\s*(?:~|to|-|–|—)\s*", text)
        if len(parts) >= 2 and parts[0] and parts[1]:
            return _as_date(parts[0]), _as_date(parts[1])
        d = _as_date(text) if text else date.today()
        return d, d

    def _as_date(value):
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        text = str(value).strip()[:10]
        return datetime.strptime(text, "%Y-%m-%d").date()

    def _as_int(value, default=0):
        if value in (None, ""):
            return default
        try:
            return int(float(str(value).replace(",", "").strip()))
        except ValueError:
            return default

    def _as_money(value, default="0"):
        if value in (None, ""):
            return Decimal(str(default)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        try:
            raw = str(value).replace(",", "").strip()
            return Decimal(raw).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except Exception:
            return Decimal(str(default)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def _as_rate(value, default=0.0):
        if value in (None, ""):
            return default
        try:
            return round(float(str(value).replace(",", "").strip()), 2)
        except (TypeError, ValueError):
            return default

    def flash_mail_result(mail, success_key, commit=False):
        if not mail.get("ok"):
            err = mail.get("error") or ""
            if err == "no_email":
                flash(t("no_email"), "danger")
            elif err in (
                "smtp_not_configured",
                "smtp_disabled",
                "graph_not_configured",
                "gmail_not_configured",
                "gmail_not_connected",
            ):
                flash(t("smtp_not_configured"), "danger")
            elif err == "smtp_auth_failed":
                flash(t("smtp_auth_failed"), "danger")
            elif err == "mail_body_required":
                flash(t("mail_body_required"), "danger")
            elif err == "smtp_recipient_refused":
                flash(t("smtp_recipient_refused"), "danger")
            elif err in ("smtp_timeout", "smtp_port_blocked", "smtp_connect_failed", "smtp_send_failed", "smtp_too_large"):
                flash(t(err), "danger")
            else:
                flash(t("mail_send_fail"), "danger")
            return False
        flash(t(success_key), "success")
        to_list = mail.get("to") or mail.get("recipients") or []
        cc_list = mail.get("cc") or []
        if to_list:
            flash(f"{t('mail_to')}: {', '.join(to_list)}", "info")
        if cc_list:
            flash(f"{t('mail_cc')}: {', '.join(cc_list)}", "info")
        if mail.get("via") == "outbox":
            flash(t("email_saved_outbox"), "info")
        return True

    def mail_log_detail(mail):
        to_list = ",".join(mail.get("to") or mail.get("recipients") or [])
        cc_list = ",".join(mail.get("cc") or [])
        via = mail.get("via") or ""
        parts = [f"to={to_list}"]
        if cc_list:
            parts.append(f"cc={cc_list}")
        if via:
            parts.append(f"via={via}")
        return "; ".join(parts)

    def invoice_compose_recipients(row, kind):
        if kind == "hq":
            return hq_copy_emails(), []
        return entity_mail_recipients(row.subsidiary)

    def parse_compose_recipients(form, row, kind):
        extra_to = emails_from_text(form.get("mail_to_extra") or "")
        extra_cc = emails_from_text(form.get("mail_cc_extra") or "")
        if form.get("mail_recipients_ready") == "1":
            return split_email_roles(form.getlist("mail_to") + extra_to, form.getlist("mail_cc") + extra_cc)
        to_list, cc_list = invoice_compose_recipients(row, kind)
        return split_email_roles(to_list + extra_to, cc_list + extra_cc)

    def render_mail_compose(kind, rows, action, cancel, hidden=None, fill=True):
        rows = list(rows or [])
        first = rows[0] if rows else None
        fill_one = bool(fill and first and len(rows) == 1)
        draft = draft_mail_content(kind, first if fill_one else None, fill=fill_one)
        to_parts = []
        cc_parts = []
        for row in rows:
            to_list, cc_list = invoice_compose_recipients(row, kind)
            to_parts.extend(to_list)
            cc_parts.extend(cc_list)
        to_choices = list(dict.fromkeys(to_parts))
        cc_choices = [e for e in dict.fromkeys(cc_parts) if e.lower() not in {x.lower() for x in to_choices}]
        attach_pdf, attach_ppt = parse_attach_formats()
        return render_template(
            "invoices/compose.html",
            kind=kind,
            rows=rows,
            draft=draft,
            action=action,
            cancel=cancel,
            hidden=hidden or {},
            selected_ids=[r.id for r in rows],
            to_choices=to_choices,
            cc_choices=cc_choices,
            to_text=", ".join(to_choices),
            cc_text=", ".join(cc_choices),
            placeholders=mail_placeholder_help(),
            bulk=len(rows) > 1,
            include_bank=parse_show_bank(),
            attach_pdf=attach_pdf,
            attach_ppt=attach_ppt,
        )

    EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
    CODE_RE = re.compile(r"([0-9]{2}[A-Za-z]{2}[0-9]{2})")
    HEADCOUNT_RE = re.compile(r"(\d+)\s*(?:명|people|persons|pax)", re.I)

    def parse_person(text):
        raw = str(text or "").strip()
        email = ""
        found = EMAIL_RE.search(raw)
        if found:
            email = found.group(0)
            raw = (raw[: found.start()] + raw[found.end() :]).strip(" \t,;|")
        code = ""
        found = CODE_RE.search(raw)
        if found:
            code = found.group(1).upper()
            raw = (raw[: found.start()] + raw[found.end() :]).strip(" \t,;|")
        name = raw.strip(" \t,;|:-")
        return code, name, email

    def parse_people_lines(raw):
        people = []
        for line in str(raw or "").replace("\r", "").splitlines():
            text = line.strip()
            if not text:
                continue
            _code, name, email = parse_person(text)
            if name or email:
                people.append({"name": name, "email": email})
        return people

    def dump_roster(people):
        return json.dumps(people or [], ensure_ascii=False)

    def load_roster(item):
        raw = (getattr(item, "learner_roster", None) or "").strip()
        if raw.startswith("["):
            try:
                data = json.loads(raw)
                if isinstance(data, list):
                    out = []
                    for person in data:
                        if not isinstance(person, dict):
                            continue
                        name = str(person.get("name") or "").strip()
                        email = str(person.get("email") or "").strip()
                        if name or email:
                            out.append({"name": name, "email": email})
                    if out:
                        return out
            except json.JSONDecodeError:
                pass
        people = []
        blob = (getattr(item, "learners", None) or getattr(item, "learner_name", None) or "").strip()
        for line in blob.splitlines():
            _code, name, email = parse_person(line)
            if name or email:
                people.append({"name": name, "email": email})
        return people

    def roster_as_text(people):
        lines = []
        for person in people or []:
            name = (person.get("name") or "").strip()
            email = (person.get("email") or "").strip()
            if name and email:
                lines.append(f"{name}, {email}")
            elif name or email:
                lines.append(name or email)
        return "\n".join(lines)

    def invoice_pdf_path(invoice):
        return PDF_DIR / f"{invoice.invoice_no}.pdf"

    def invoice_show_bank():
        return bool(getattr(Config, "INVOICE_SHOW_BANK", True))

    def parse_show_bank(default=None):
        if request.form.get("invoice_show_bank_ready") == "1":
            return request.form.get("invoice_show_bank") in {"1", "on", "true"}
        raw = request.args.get("bank")
        if raw is None:
            return invoice_show_bank() if default is None else bool(default)
        return str(raw).strip().lower() not in {"0", "off", "false", "no"}

    def parse_attach_formats():
        if request.form.get("attach_format_ready") == "1":
            attach_pdf = request.form.get("attach_pdf") in {"1", "on", "true"}
            attach_ppt = request.form.get("attach_ppt") in {"1", "on", "true"}
            if not attach_pdf and not attach_ppt:
                attach_pdf = True
            return attach_pdf, attach_ppt
        return True, False

    def rebuild_pdf(invoice, show_bank=None):
        if show_bank is None:
            show_bank = invoice_show_bank()
        path = invoice_pdf_path(invoice)
        generate_invoice_pdf(invoice, path, show_bank=show_bank)
        invoice.pdf_path = str(path)
        return path

    def apply_invoice_totals(invoice):
        if invoice.items:
            invoice.qty = sum(it.qty for it in invoice.items) or invoice.qty
            invoice.amount_krw = sum((it.amount_krw or 0) for it in invoice.items)
            if invoice.qty:
                invoice.unit_price_krw = (
                    Decimal(str(invoice.amount_krw)) / Decimal(invoice.qty)
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            invoice.amount_krw = Decimal(str(invoice.qty or 0)) * Decimal(str(invoice.unit_price_krw or 0))
        invoice.amount_fx = money_fx(invoice.amount_krw, invoice.exchange_rate)

    def apply_invoice_header_from_items(invoice):
        items = list(invoice.items or [])
        titles = [(it.description or "").strip() for it in items if (it.description or "").strip()]
        if len(titles) == 1:
            invoice.education_name = titles[0]
        elif titles:
            joined = " / ".join(titles)
            invoice.education_name = joined if len(joined) <= 300 else f"{titles[0]} (+{len(titles) - 1})"
        starts = [it.period_start for it in items if it.period_start]
        ends = [it.period_end for it in items if it.period_end]
        if starts:
            invoice.period_start = min(starts)
        if ends:
            invoice.period_end = max(ends)
        invoice.instructor = ", ".join(
            dict.fromkeys(it.instructor for it in items if it.instructor)
        )
        unique_tids = list(dict.fromkeys(it.training_id for it in items if it.training_id))
        invoice.training_id = unique_tids[0] if len(unique_tids) == 1 else None
        apply_invoice_totals(invoice)

    def invoice_item_from_training(training, people):
        qty = billed_qty_for_entity(training, people=people, fallback=max(len(people or []), 1))
        named = [p["name"] for p in people if p.get("name")]
        return InvoiceItem(
            training_id=training.id,
            learner_name=named[0] if len(named) == 1 else "",
            learners=roster_as_text(people),
            learner_roster=dump_roster(people),
            description=training_title_en(training),
            instructor=training.instructor,
            period_start=training.start_date,
            period_end=training.end_date,
            qty=qty,
            unit_price_krw=training.unit_price_krw,
            amount_krw=qty * training.unit_price_krw,
        )

    def filtered_invoices(db, user, year=None, half=None, status=None):
        q = db.query(Invoice)
        if user.role != "admin":
            q = q.filter(Invoice.subsidiary_id == user.subsidiary_id)
        if year is None:
            year = request.form.get("year", type=int) or request.args.get("year", type=int)
        if half is None:
            half = request.form.get("half", type=int) or request.args.get("half", type=int)
        if status is None:
            status = (request.args.get("status") or request.form.get("status") or "").strip()
        elif status is False:
            status = ""
        else:
            status = str(status).strip()
        code = request.args.get("subsidiary", "").strip()
        qtext = request.args.get("q", "").strip()
        company = request.args.get("company", "").strip()
        region = request.args.get("region", "").strip()
        country = request.args.get("country", "").strip()
        if year:
            q = q.filter(Invoice.year == year)
        if half:
            q = q.filter(Invoice.half == half)
        if status:
            q = q.filter(Invoice.status == status)
        admin_entity = user.role == "admin" and bool(code or company or region or country)
        need_sub = bool(qtext or admin_entity)
        if need_sub:
            q = q.join(Subsidiary, Invoice.subsidiary_id == Subsidiary.id)
        if admin_entity:
            if code:
                q = q.filter(Subsidiary.code == code)
            if company:
                q = q.filter(Subsidiary.company == company)
            if region:
                q = q.filter(or_(Subsidiary.region == region, Subsidiary.region_en == region))
            if country:
                q = q.filter(or_(Subsidiary.country == country, Subsidiary.country_en == country))
        if qtext:
            like = f"%{qtext}%"
            clauses = [
                Invoice.invoice_no.ilike(like),
                Invoice.education_name.ilike(like),
            ]
            if need_sub:
                clauses.extend(
                    [
                        Subsidiary.code.ilike(like),
                        Subsidiary.name_en.ilike(like),
                        Subsidiary.name_ko.ilike(like),
                        Subsidiary.company.ilike(like),
                        Subsidiary.country.ilike(like),
                        Subsidiary.country_en.ilike(like),
                        Subsidiary.region.ilike(like),
                        Subsidiary.region_en.ilike(like),
                    ]
                )
            q = q.filter(or_(*clauses))
        return q.order_by(Invoice.created_at.desc())

    def dashboard_stats(db, user, year, half):
        q = db.query(Invoice).filter(Invoice.status != "draft")
        if user.role != "admin":
            q = q.filter(Invoice.subsidiary_id == user.subsidiary_id)
        if year:
            q = q.filter(Invoice.year == year)
        if half:
            q = q.filter(Invoice.half == half)
        invoices = q.all()
        total_krw = sum(i.amount_krw for i in invoices)
        usd = sum(float(i.amount_fx) for i in invoices if i.currency == "USD")
        eur = sum(float(i.amount_fx) for i in invoices if i.currency == "EUR")
        paid_krw = sum(i.amount_krw for i in invoices if i.status == "paid")
        paid_usd = sum(float(i.amount_fx) for i in invoices if i.status == "paid" and i.currency == "USD")
        paid_eur = sum(float(i.amount_fx) for i in invoices if i.status == "paid" and i.currency == "EUR")

        issued = [i for i in invoices if i.status in ("issued", "acknowledged", "paid")]
        by_sub = {}
        for inv in issued:
            by_sub.setdefault(inv.subsidiary_id, []).append(inv)
        ack_entities = 0
        pending_entities = 0
        for _sid, items in by_sub.items():
            if any(i.status == "issued" for i in items):
                pending_entities += 1
            else:
                ack_entities += 1
        entity_total = db.query(Subsidiary).count() if user.role == "admin" else 1
        no_invoice = max(entity_total - len(by_sub), 0)
        counts = {
            "draft": db.query(Invoice).filter(Invoice.status == "draft"),
            "issued": db.query(Invoice).filter(Invoice.status == "issued"),
            "acknowledged": db.query(Invoice).filter(Invoice.status == "acknowledged"),
            "paid": db.query(Invoice).filter(Invoice.status == "paid"),
        }
        if user.role != "admin":
            for k in counts:
                counts[k] = counts[k].filter(Invoice.subsidiary_id == user.subsidiary_id)
        if year:
            for k in counts:
                counts[k] = counts[k].filter(Invoice.year == year)
        if half:
            for k in counts:
                counts[k] = counts[k].filter(Invoice.half == half)
        status_counts = {k: q.count() for k, q in counts.items()}
        recent_q = db.query(Invoice)
        if user.role != "admin":
            recent_q = recent_q.filter(Invoice.subsidiary_id == user.subsidiary_id)
        recent = recent_q.order_by(Invoice.updated_at.desc()).limit(8).all()
        return {
            "total_krw": total_krw,
            "usd": usd,
            "eur": eur,
            "paid_krw": paid_krw,
            "paid_usd": paid_usd,
            "paid_eur": paid_eur,
            "ack_entities": ack_entities,
            "pending_entities": pending_entities,
            "no_invoice": no_invoice,
            "entity_total": entity_total,
            "issued_count": len(issued),
            "status_counts": status_counts,
            "recent": recent,
        }

    # ---------- auth ----------
    @app.route("/lang/<code>")
    def lang(code):
        session["lang"] = "en" if code == "en" else "ko"
        return redirect(request.referrer or url_for(home_endpoint()))

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user():
            return redirect(url_for(home_endpoint()))
        if request.method == "POST":
            db = Session()
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            user = db.query(User).filter_by(username=username).first()
            if not user or not check_password_hash(user.password_hash, password):
                flash(t("login_fail"), "danger")
                return render_template("login.html")
            if not user.is_active:
                flash(t("account_disabled"), "danger")
                return render_template("login.html")
            session["user_id"] = user.id
            user.last_login_at = utcnow()
            log_action(db, "user", user.id, "LOGIN", username)
            db.commit()
            if user.must_change_password:
                return redirect(url_for("change_password"))
            return redirect(url_for(home_endpoint(user)))
        return render_template("login.html")

    @app.route("/logout")
    def logout():
        session.clear()
        return redirect(url_for("login"))

    @app.route("/change-password", methods=["GET", "POST"])
    @login_required
    def change_password():
        user = current_user()
        if request.method == "POST":
            db = Session()
            user = db.get(User, user.id)
            current = request.form.get("current_password") or ""
            new = request.form.get("new_password") or ""
            confirm = request.form.get("confirm_password") or ""
            if not check_password_hash(user.password_hash, current):
                flash(t("wrong_current"), "danger")
            elif len(new) < 8:
                flash(t("pw_too_short"), "danger")
            elif new != confirm:
                flash(t("pw_mismatch"), "danger")
            elif check_password_hash(user.password_hash, new):
                flash(t("pw_same"), "danger")
            else:
                user.password_hash = generate_password_hash(new)
                user.must_change_password = False
                log_action(db, "user", user.id, "PASSWORD_CHANGE", user.username)
                db.commit()
                flash(t("pw_changed"), "success")
                return redirect(url_for(home_endpoint(user)))
        return render_template("change_password.html", forced=user.must_change_password)

    @app.route("/")
    @login_required
    def home():
        return redirect(url_for(home_endpoint()))

    @app.route("/dashboard")
    @login_required
    def dashboard():
        db = Session()
        user = current_user()
        if user.role != "admin":
            return redirect(url_for("invoices"))
        year = request.args.get("year", type=int) or date.today().year
        if "half" in request.args:
            half = request.args.get("half", type=int)
        else:
            half = half_from_date(date.today())
        stats = dashboard_stats(db, user, year, half)
        years = [y for y in range(date.today().year - 3, date.today().year + 2)]
        if half in (1, 2):
            pstart, pend = half_bounds(year, half)
            training_count = (
                db.query(Training)
                .filter(Training.start_date >= pstart, Training.start_date <= pend)
                .count()
            )
        else:
            training_count = db.query(Training).count()
        return render_template(
            "dashboard.html",
            stats=stats,
            year=year,
            half=half,
            years=years,
            training_count=training_count,
            sub_count=db.query(Subsidiary).count(),
        )

    @app.route("/settings/stamp", methods=["POST"])
    @admin_required
    def stamp_upload():
        db = Session()
        f = request.files.get("stamp")
        if not f or not f.filename or not allowed_stamp(f.filename):
            flash(t("stamp_invalid"), "danger")
            return redirect(url_for("hq_settings"))
        try:
            img = Image.open(f.stream).convert("RGBA")
            img.thumbnail((900, 900))
            STAMP_PATH.parent.mkdir(parents=True, exist_ok=True)
            img.save(STAMP_PATH, "PNG")
        except Exception:
            flash(t("stamp_invalid"), "danger")
            return redirect(url_for("hq_settings"))
        log_action(db, "settings", "stamp", "UPLOAD", secure_filename(f.filename))
        db.commit()
        flash(t("stamp_ok"), "success")
        return redirect(url_for("hq_settings"))

    @app.route("/settings/stamp/delete", methods=["POST"])
    @admin_required
    def stamp_delete():
        db = Session()
        if STAMP_PATH.exists():
            STAMP_PATH.unlink()
        log_action(db, "settings", "stamp", "DELETE", "")
        db.commit()
        flash(t("stamp_removed"), "success")
        return redirect(url_for("hq_settings"))

    @app.route("/settings/stamp/preview")
    @admin_required
    def stamp_preview():
        if not STAMP_PATH.exists():
            return redirect(url_for("hq_settings"))
        return send_file(STAMP_PATH, mimetype="image/png")

    @app.route("/settings", methods=["GET", "POST"])
    @admin_required
    def hq_settings():
        db = Session()
        hq = load_hq_settings()
        if request.method == "POST":
            payload = {
                "HQ_COPY_EMAIL": (request.form.get("hq_copy_email") or "").strip(),
                "PGU_NAME": (request.form.get("pgu_name") or "").strip(),
                "PGU_DEPT": (request.form.get("pgu_dept") or "").strip(),
                "PGU_ADDRESS": (request.form.get("pgu_address") or "").replace("\r", "").strip(),
                "PGU_PHONE": (request.form.get("pgu_phone") or "").strip(),
                "PGU_SIGNATORY": (request.form.get("pgu_signatory") or "").strip(),
                "PGU_TITLE": (request.form.get("pgu_title") or "").strip(),
                "BANK_NAME": (request.form.get("bank_name") or "").strip(),
                "BANK_BRANCH": (request.form.get("bank_branch") or "").strip(),
                "BANK_ACCOUNT_NAME": (request.form.get("bank_account_name") or "").strip(),
                "BANK_ACCOUNT_NO": (request.form.get("bank_account_no") or "").strip(),
                "BANK_SWIFT": (request.form.get("bank_swift") or "").strip(),
                "INVOICE_SHOW_BANK": request.form.get("invoice_show_bank") in {"1", "on", "true"},
                "MAIL_TPL_ISSUE_SUBJECT": (request.form.get("mail_tpl_issue_subject") or "").strip(),
                "MAIL_TPL_ISSUE_BODY": (request.form.get("mail_tpl_issue_body") or "").replace("\r", "").strip(),
                "MAIL_TPL_REMIND_SUBJECT": (request.form.get("mail_tpl_remind_subject") or "").strip(),
                "MAIL_TPL_REMIND_BODY": (request.form.get("mail_tpl_remind_body") or "").replace("\r", "").strip(),
                "MAIL_TPL_RESEND_SUBJECT": (request.form.get("mail_tpl_resend_subject") or "").strip(),
                "MAIL_TPL_RESEND_BODY": (request.form.get("mail_tpl_resend_body") or "").replace("\r", "").strip(),
                "MAIL_TPL_HQ_SUBJECT": (request.form.get("mail_tpl_hq_subject") or "").strip(),
                "MAIL_TPL_HQ_BODY": (request.form.get("mail_tpl_hq_body") or "").replace("\r", "").strip(),
            }
            if not payload["PGU_NAME"] or not payload["PGU_ADDRESS"]:
                flash(t("required"), "danger")
            elif not parse_emails(payload["HQ_COPY_EMAIL"]):
                flash(t("hq_email_invalid"), "danger")
            else:
                hq = save_hq_settings(payload)
                log_action(db, "settings", "hq", "UPDATE", payload["HQ_COPY_EMAIL"])
                db.commit()
                flash(t("saved"), "success")
                return redirect(url_for("hq_settings"))
        return render_template("settings.html", hq=hq, stamp_exists=STAMP_PATH.exists())

    @app.route("/settings/mail/test", methods=["GET", "POST"])
    @admin_required
    def mail_test():
        if request.method != "POST":
            return redirect(url_for("hq_settings"))
        db = Session()
        try:
            mail = send_test_email(request.form.get("test_to") or "")
            flash_mail_result(mail, "mail_test_ok")
            log_action(
                db,
                "settings",
                "mail",
                "TEST",
                mail_log_detail(mail) if mail.get("ok") else (mail.get("error") or "fail"),
            )
            db.commit()
        except Exception:
            logging.getLogger("pgu.mail").exception("Test mail route failed")
            try:
                db.rollback()
            except Exception:
                pass
            flash(t("mail_send_fail"), "danger")
        return redirect(url_for("hq_settings"))

    # ---------- subsidiaries ----------
    def subsidiary_query(db):
        qtext = request.args.get("q", "").strip()
        company = request.args.get("company", "").strip()
        region = request.args.get("region", "").strip()
        country = request.args.get("country", "").strip()
        entity_type = request.args.get("entity_type", "").strip()
        status = request.args.get("status", "").strip()
        q = db.query(Subsidiary)
        if qtext:
            like = f"%{qtext}%"
            q = q.filter(
                or_(
                    Subsidiary.code.ilike(like),
                    Subsidiary.name_ko.ilike(like),
                    Subsidiary.name_en.ilike(like),
                    Subsidiary.country.ilike(like),
                    Subsidiary.region.ilike(like),
                    Subsidiary.region_en.ilike(like),
                    Subsidiary.entity_type.ilike(like),
                    Subsidiary.company.ilike(like),
                )
            )
        if company:
            q = q.filter(Subsidiary.company == company)
        if region:
            q = q.filter(or_(Subsidiary.region == region, Subsidiary.region_en == region))
        if country:
            q = q.filter(or_(Subsidiary.country == country, Subsidiary.country_en == country))
        if entity_type:
            q = q.filter(Subsidiary.entity_type == entity_type)
        if status in ("active", "inactive"):
            q = q.filter(Subsidiary.status == status)
        return q.order_by(Subsidiary.list_no.is_(None), Subsidiary.list_no.asc(), Subsidiary.code.asc(), Subsidiary.id.asc())

    def subsidiary_filter_options(db):
        rows = db.query(Subsidiary).all()
        companies = sorted({(r.company or "").strip() for r in rows if (r.company or "").strip()})
        countries = country_filter_choices(rows, session.get("lang", "ko"))
        return {
            "q": request.args.get("q", "").strip(),
            "company": request.args.get("company", "").strip(),
            "region": request.args.get("region", "").strip(),
            "country": request.args.get("country", "").strip(),
            "entity_type": request.args.get("entity_type", "").strip(),
            "status": request.args.get("status", "").strip(),
            "companies": companies,
            "countries": countries,
        }

    @app.route("/subsidiaries")
    @admin_required
    def subsidiaries():
        db = Session()
        rows = subsidiary_query(db).all()
        return render_template(
            "subsidiaries/list.html",
            rows=rows,
            filters=subsidiary_filter_options(db),
            json_ready=MASTER_JSON.exists(),
            regions=REGIONS,
        )

    def save_subsidiary(sub, form, db, is_new=False):
        sub.code = (form.get("code") or sub.code or "").strip().upper()
        try:
            list_no = int(form.get("list_no") or 0)
        except (TypeError, ValueError):
            list_no = 0
        sub.list_no = list_no or None
        sub.company = (form.get("company") or "").strip()
        ko, en = resolve_region(form.get("region"), form.get("region_en"), country=form.get("country"), country_en=form.get("country_en"))
        if not ko:
            raise ValueError("region")
        sub.region = ko
        sub.region_en = en
        sub.country = (form.get("country") or "").strip()
        sub.country_en = (form.get("country_en") or "").strip()
        resolved_type = resolve_entity_type(form.get("entity_type"))
        if resolved_type:
            sub.entity_type = resolved_type
        elif not getattr(sub, "entity_type", None):
            sub.entity_type = ""
        sub.name_ko = (form.get("name_ko") or "").strip()
        sub.name_en = (form.get("name_en") or "").strip()
        sub.address_en = (form.get("address_en") or "").strip()
        sub.notes = (form.get("notes") or "").strip()
        if hasattr(form, "getlist"):
            contact = form.getlist("contact_emails")
            expatriate = form.getlist("hr_emails")
        else:
            contact = []
            expatriate = []
        if contact or (hasattr(form, "getlist") and "contact_emails" in form):
            sub.emails = emails_to_text(contact)
        else:
            emails = (form.get("emails") or "").replace("\r", "")
            sub.emails = emails_to_text(emails_from_text(emails) or [e.strip() for e in emails.replace("\n", ";").split(";") if e.strip()])
        if expatriate or (hasattr(form, "getlist") and "hr_emails" in form):
            sub.hr_emails = emails_to_text(expatriate)
        else:
            sub.hr_emails = emails_to_text(emails_from_text(form.get("hr_emails") or ""))
        sub.phone = (form.get("phone") or "").strip()
        sub.status = form.get("status") or "active"
        same_code = db.query(Subsidiary).filter(Subsidiary.code == sub.code)
        if getattr(sub, "id", None):
            same_code = same_code.filter(Subsidiary.id != sub.id)
        sub.needs_review = bool(same_code.count())
        sub.updated_at = utcnow()
        if is_new:
            db.add(sub)
            db.flush()
            ensure_login_user(db, sub)
        elif sub.user:
            sub.user.is_active = sub.status == "active"

    @app.route("/subsidiaries/new", methods=["GET", "POST"])
    @admin_required
    def subsidiary_new():
        db = Session()
        if request.method == "POST":
            code = (request.form.get("code") or "").strip().upper()
            if not code:
                flash(t("required"), "danger")
            else:
                try:
                    if db.query(Subsidiary).filter_by(code=code).first():
                        flash(t("duplicate_code_review"), "warning")
                    sub = Subsidiary(code=code)
                    save_subsidiary(sub, request.form, db, is_new=True)
                    log_action(db, "subsidiary", f"{sub.id}:{sub.code}", "CREATE", sub.name_en)
                    db.commit()
                    flash(t("saved"), "success")
                    return redirect(url_for("subsidiaries"))
                except Exception:
                    db.rollback()
                    flash(t("required"), "danger")
        return render_template(
            "subsidiaries/form.html",
            row=None,
            regions=REGIONS,
            entity_types=ENTITY_TYPES,
            contact_list=[],
            hr_list=[],
        )

    @app.route("/subsidiaries/<int:sid>/edit", methods=["GET", "POST"])
    @admin_required
    def subsidiary_edit(sid):
        db = Session()
        row = db.get(Subsidiary, sid)
        if not row:
            flash(t("not_found"), "danger")
            return redirect(url_for("subsidiaries"))
        if request.method == "POST":
            try:
                save_subsidiary(row, request.form, db, is_new=False)
                log_action(db, "subsidiary", row.code, "UPDATE", row.name_en)
                db.commit()
                flash(t("saved"), "success")
                return redirect(url_for("subsidiaries"))
            except Exception:
                db.rollback()
                flash(t("required"), "danger")
        return render_template(
            "subsidiaries/form.html",
            row=row,
            regions=REGIONS,
            entity_types=ENTITY_TYPES,
            contact_list=emails_from_text(row.emails),
            hr_list=emails_from_text(row.hr_emails),
        )

    @app.route("/subsidiaries/<int:sid>/reset-password", methods=["POST"])
    @admin_required
    def subsidiary_reset(sid):
        db = Session()
        row = db.get(Subsidiary, sid)
        if row and row.user:
            row.user.password_hash = generate_password_hash(Config.INITIAL_SUBSIDIARY_PASSWORD)
            row.user.must_change_password = True
            log_action(db, "subsidiary", row.code, "PASSWORD_RESET", row.user.username)
            db.commit()
            flash(t("pw_reset_ok"), "success")
        return redirect(url_for("subsidiaries"))

    @app.route("/subsidiaries/<int:sid>/delete", methods=["POST"])
    @admin_required
    def subsidiary_delete(sid):
        db = Session()
        row = db.get(Subsidiary, sid)
        if not row:
            flash(t("not_found"), "danger")
            return redirect(url_for("subsidiaries"))
        linked = db.query(Invoice).filter_by(subsidiary_id=sid).count()
        if linked:
            flash(t("cannot_delete_subsidiary"), "danger")
            return redirect(url_for("subsidiaries"))
        code = row.code
        if row.user:
            db.delete(row.user)
        db.delete(row)
        log_action(db, "subsidiary", code, "DELETE", "")
        db.commit()
        flash(t("subsidiary_deleted"), "success")
        return redirect(url_for("subsidiaries"))

    @app.route("/subsidiaries/export")
    @admin_required
    def subsidiaries_export():
        db = Session()
        rows = subsidiary_query(db).all()
        wb = Workbook()
        ws = wb.active
        ws.title = "subsidiaries"
        headers = [
            "id",
            "list_no",
            "code",
            "company",
            "region",
            "region_en",
            "country",
            "country_en",
            "entity_type",
            "name_ko",
            "name_en",
            "address_en",
            "notes",
            "emails",
            "hr_emails",
            "phone",
            "status",
            "needs_review",
        ]
        ws.append(headers)
        for row in rows:
            ws.append(
                [
                    row.id,
                    getattr(row, "list_no", None) or "",
                    row.code,
                    getattr(row, "company", "") or "",
                    row.region,
                    row.region_en,
                    row.country,
                    row.country_en,
                    getattr(row, "entity_type", "") or "",
                    row.name_ko,
                    row.name_en,
                    row.address_en,
                    getattr(row, "notes", "") or "",
                    row.emails,
                    getattr(row, "hr_emails", "") or "",
                    row.phone,
                    row.status,
                    "Y" if getattr(row, "needs_review", False) else "",
                ]
            )
        bio = BytesIO()
        wb.save(bio)
        bio.seek(0)
        return send_file(
            bio,
            as_attachment=True,
            download_name="subsidiary_master.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.route("/subsidiaries/template")
    @admin_required
    def subsidiary_template():
        wb = Workbook()
        ws = wb.active
        ws.title = "subsidiaries"
        headers = [
            "id",
            "list_no",
            "code",
            "company",
            "region",
            "region_en",
            "country",
            "country_en",
            "entity_type",
            "name_ko",
            "name_en",
            "address_en",
            "notes",
            "emails",
            "hr_emails",
            "phone",
            "status",
        ]
        ws.append(headers)
        ws.append(
            [
                "",
                "99",
                "08XX01",
                "포스코",
                "동남아시아",
                "Southeast Asia",
                "샘플",
                "Sample",
                "생산법인",
                "샘플법인",
                "POSCO Sample Co., Ltd.",
                "1 Sample Street, City",
                "",
                "finance@example.com; training@example.com",
                "hr.expat@example.com",
                "+82-32-200-0000",
                "active",
            ]
        )
        bio = BytesIO()
        wb.save(bio)
        bio.seek(0)
        return send_file(
            bio,
            as_attachment=True,
            download_name="subsidiary_master_template.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.route("/subsidiaries/upload", methods=["POST"])
    @admin_required
    def subsidiary_upload():
        db = Session()
        f = request.files.get("file")
        if not f or not allowed_file(f.filename):
            flash(t("invalid_file"), "danger")
            return redirect(url_for("subsidiaries"))
        try:
            rows = load_table(f)
        except Exception:
            flash(t("upload_fail"), "danger")
            return redirect(url_for("subsidiaries"))
        created = updated = errors = 0
        for row in rows:
            try:
                sid = str(norm_key(row, "id", "고유번호") or "").strip()
                code = str(norm_key(row, "code", "법인코드")).strip().upper()
                if not code and not sid:
                    errors += 1
                    continue
                sub = None
                if sid.isdigit():
                    sub = db.get(Subsidiary, int(sid))
                if sub is None and code:
                    named = str(norm_key(row, "name_en", "영문법인명", "official_name", "인보이스내공식법인명") or "").strip()
                    cands = db.query(Subsidiary).filter_by(code=code).all()
                    if len(cands) == 1:
                        sub = cands[0]
                    elif named:
                        sub = next((c for c in cands if (c.name_en or "").strip().lower() == named.lower()), None)
                is_new = sub is None
                if is_new:
                    if not code:
                        errors += 1
                        continue
                    sub = Subsidiary(code=code)
                payload = {
                    "code": code or sub.code,
                    "list_no": str(norm_key(row, "list_no", "순번", "no") or getattr(sub, "list_no", "") or ""),
                    "company": str(norm_key(row, "company", "회사") or getattr(sub, "company", "") or ""),
                    "region": str(norm_key(row, "region", "권역") or sub.region or ""),
                    "region_en": str(norm_key(row, "region_en", "권역영문") or getattr(sub, "region_en", "") or ""),
                    "country": str(norm_key(row, "country", "국가") or getattr(sub, "country", "") or ""),
                    "country_en": str(norm_key(row, "country_en", "국가영문") or getattr(sub, "country_en", "") or ""),
                    "entity_type": str(norm_key(row, "entity_type", "해외법인유형", "법인유형") or getattr(sub, "entity_type", "") or ""),
                    "name_ko": str(norm_key(row, "name_ko", "법인명", "정식명") or getattr(sub, "name_ko", "") or ""),
                    "name_en": str(norm_key(row, "name_en", "영문법인명", "official_name", "인보이스내공식법인명") or getattr(sub, "name_en", "") or ""),
                    "address_en": str(norm_key(row, "address_en", "공식영문주소", "법인주소") or getattr(sub, "address_en", "") or ""),
                    "notes": str(norm_key(row, "notes", "기타정보", "비고") or getattr(sub, "notes", "") or ""),
                    "emails": str(norm_key(row, "emails", "이메일", "담당자이메일") or getattr(sub, "emails", "") or ""),
                    "hr_emails": str(norm_key(row, "hr_emails", "인사주재원이메일") or getattr(sub, "hr_emails", "") or ""),
                    "phone": str(norm_key(row, "phone", "연락처") or getattr(sub, "phone", "") or ""),
                    "status": str(norm_key(row, "status", "계정상태") or getattr(sub, "status", "active") or "active"),
                }
                save_subsidiary(sub, payload, db, is_new=is_new)
                if is_new:
                    created += 1
                    log_action(db, "subsidiary", f"{sub.id}:{sub.code}", "BULK_CREATE", payload["name_en"])
                else:
                    updated += 1
                    log_action(db, "subsidiary", f"{sub.id}:{sub.code}", "BULK_UPDATE", payload["name_en"])
            except Exception:
                errors += 1
        mark_duplicate_codes(db)
        db.commit()
        flash(f"{t('upload_ok')} · {t('created_n')} {created} / {t('updated_n')} {updated} / {t('errors')} {errors}", "success")
        return redirect(url_for("subsidiaries"))

    @app.route("/subsidiaries/import-json", methods=["POST"])
    @admin_required
    def subsidiaries_import_json():
        db = Session()
        if not MASTER_JSON.exists():
            flash(t("master_json_missing"), "danger")
            return redirect(url_for("subsidiaries"))
        freeze_issued_parties(db)
        result = import_master_json(db)
        log_action(
            db,
            "subsidiary",
            "master",
            "JSON_IMPORT",
            f"created={result['created']} updated={result['updated']} errors={result['errors']}",
        )
        db.commit()
        flash(
            f"{t('master_json_ok')} · {t('created_n')} {result['created']} / {t('updated_n')} {result['updated']} / {t('errors')} {result['errors']}",
            "success",
        )
        return redirect(url_for("subsidiaries"))

    # ---------- profile (entity) ----------
    @app.route("/profile", methods=["GET", "POST"])
    @login_required
    def profile():
        user = current_user()
        if user.role != "subsidiary" or not user.subsidiary_id:
            flash(t("no_permission"), "danger")
            return redirect(url_for(home_endpoint(user)))
        db = Session()
        row = db.get(Subsidiary, user.subsidiary_id)
        if request.method == "POST":
            row.address_en = (request.form.get("address_en") or "").strip()
            emails = (request.form.get("emails") or "").replace("\r", "")
            parsed = parse_emails(emails)
            row.emails = "; ".join(parsed) if parsed else emails.replace("\n", "; ")
            row.phone = (request.form.get("phone") or "").strip()
            row.notes = (request.form.get("notes") or "").strip()
            row.updated_at = utcnow()
            log_action(db, "subsidiary", row.code, "SELF_UPDATE", "address/emails/phone/notes")
            db.commit()
            flash(t("saved"), "success")
            return redirect(url_for("profile"))
        return render_template("profile.html", row=row)

    # ---------- trainings ----------
    def issued_training_id_set(db, training_ids=None):
        item_q = (
            db.query(InvoiceItem.training_id)
            .join(Invoice)
            .filter(Invoice.status != "draft", InvoiceItem.training_id.isnot(None))
        )
        header_q = db.query(Invoice.training_id).filter(
            Invoice.status != "draft", Invoice.training_id.isnot(None)
        )
        if training_ids:
            item_q = item_q.filter(InvoiceItem.training_id.in_(training_ids))
            header_q = header_q.filter(Invoice.training_id.in_(training_ids))
        out = {row[0] for row in item_q.all() if row[0]}
        out.update(row[0] for row in header_q.all() if row[0])
        return out

    def training_period_meta(row):
        start = row.start_date
        return {
            "year": start.year if start else 0,
            "half": half_from_date(start) if start else 0,
            "session": training_session(row),
        }

    def training_group_label(meta, year=None, half=None):
        bits = []
        use_year = year if year else meta.get("year")
        use_half = half if half else meta.get("half")
        if use_year:
            bits.append(str(use_year))
        if use_half:
            bits.append(t(f"half_{use_half}_short"))
        s = meta.get("session") or 0
        if s:
            bits.append(t("session_n").replace("{n}", str(s)))
        return " · ".join(bits) if bits else "-"

    def trainings_for_period(db, year, half):
        start, end = half_bounds(year, half)
        return (
            db.query(Training)
            .filter(Training.start_date >= start, Training.start_date <= end)
            .order_by(Training.start_date.desc(), Training.id.desc())
            .all()
        )

    def period_hub_years(db, user):
        years = {date.today().year}
        for start, in db.query(Training.start_date).all():
            if start:
                years.add(start.year)
        inv_q = db.query(Invoice.year)
        if user.role != "admin":
            inv_q = inv_q.filter(Invoice.subsidiary_id == user.subsidiary_id)
        for (y,) in inv_q.all():
            if y:
                years.add(int(y))
        years.update(y for y, _h in load_declared_periods())
        return sorted(years, reverse=True)

    def period_card_stats(db, user, year, half):
        trains = trainings_for_period(db, year, half)
        inv_q = db.query(Invoice).filter(Invoice.year == year, Invoice.half == half)
        if user.role != "admin":
            inv_q = inv_q.filter(Invoice.subsidiary_id == user.subsidiary_id)
        return {
            "training_count": len(trains),
            "learner_count": sum(training_headcount(tr) for tr in trains),
            "invoice_count": inv_q.count(),
        }

    def unassigned_invoice_count(db, user):
        q = db.query(Invoice).filter(or_(Invoice.year < 2000, ~Invoice.half.in_([1, 2])))
        if user.role != "admin":
            q = q.filter(Invoice.subsidiary_id == user.subsidiary_id)
        return q.count()

    def render_period_hub(kind):
        db = Session()
        user = current_user()
        year_groups = []
        for year in period_hub_years(db, user):
            cards = []
            for half in (1, 2):
                stats = period_card_stats(db, user, year, half)
                cards.append(
                    {
                        "half": half,
                        "label": period_label(year, half),
                        "url": url_for("trainings_period" if kind == "trainings" else "invoices_period", year=year, half=half),
                        "empty": stats["training_count"] == 0 and stats["invoice_count"] == 0,
                        **stats,
                    }
                )
            year_groups.append((year, cards))
        return render_template(
            "periods/hub.html",
            kind=kind,
            page_label=t("trainings") if kind == "trainings" else (t("invoices") if user.role == "admin" else t("inbox")),
            hub_help=t(
                "period_hub_help_trainings"
                if kind == "trainings"
                else (
                    "period_hub_help_invoices"
                    if user.role == "admin"
                    else "period_hub_help_invoices_corp"
                )
            ),
            year_groups=year_groups,
            unassigned_count=unassigned_invoice_count(db, user),
        )

    def period_participation(db, trainings):
        subs = {row.code.upper(): row for row in db.query(Subsidiary).all()}
        bucket = {}
        for tr in trainings:
            counts = entity_headcount_map(tr)
            for code, n in counts.items():
                item = bucket.setdefault(code, {"code": code, "name": "", "learners": 0, "programs": 0})
                sub = subs.get(code)
                item["name"] = (sub.name_en or sub.name_ko or code) if sub else code
                item["learners"] += n
                item["programs"] += 1
        return sorted(bucket.values(), key=lambda row: row["code"])

    @app.route("/trainings")
    @admin_required
    def trainings():
        return render_period_hub("trainings")

    @app.route("/trainings/<int:year>/h<int:half>")
    @admin_required
    def trainings_period(year, half):
        year, half = parse_period_pair(year, half)
        db = Session()
        rows = trainings_for_period(db, year, half)
        issued_ids = issued_training_id_set(db, [row.id for row in rows])
        usage = (request.args.get("usage") or "all").strip()
        if usage not in ("open", "issued", "all"):
            usage = "all"
        metas = {row.id: training_period_meta(row) for row in rows}
        filtered = []
        for row in rows:
            meta = metas[row.id]
            used = row.id in issued_ids
            if usage == "open" and used:
                continue
            if usage == "issued" and not used:
                continue
            filtered.append(row)
        filtered.sort(
            key=lambda row: (
                metas[row.id]["session"],
                row.start_date or date.min,
                row.id,
            ),
            reverse=True,
        )
        groups = []
        current = None
        for row in filtered:
            meta = metas[row.id]
            key = meta["session"]
            if not current or current["key"] != key:
                current = {"key": key, "meta": meta, "label": training_group_label(meta, year, half), "rows": []}
                groups.append(current)
            current["rows"].append(row)
        extras = training_form_extras(db)
        ctx = period_ctx(year, half, "trainings")
        return render_template(
            "trainings/list.html",
            rows=filtered,
            groups=groups,
            metas=metas,
            issued_ids=issued_ids,
            learner_counts={row.id: training_headcount(row) for row in filtered},
            filters={"usage": usage},
            participation=period_participation(db, rows),
            **ctx,
            **extras,
        )

    def save_training(row, form):
        row.title = (form.get("title") or "").strip()
        row.title_en = (form.get("title_en") or "").strip() or row.title
        row.start_date = _as_date(form.get("start_date"))
        row.end_date = _as_date(form.get("end_date"))
        row.instructor = (form.get("instructor") or "").strip()
        row.unit_price_krw = _as_money(form.get("unit_price_krw"))
        row.learners = (form.get("learners") or "").strip()
        if not row.learners:
            raise RuntimeError("learners_required")
        raw_session = form.get("session_no")
        if raw_session in (None, ""):
            row.session_no = infer_session(row.title, row.title_en)
        else:
            row.session_no = max(_as_int(raw_session, default=0), 0)
        raw_count = form.get("learner_count")
        if raw_count in (None, ""):
            grouped, unknown = parse_training_learners(row.learners)
            row.learner_count = sum(len(people) for people in grouped.values()) + len(unknown)
        else:
            row.learner_count = max(_as_int(raw_count, default=0), 0)
        row.updated_at = utcnow()
        return row

    def copy_suffix(text, suffix):
        raw = (text or "").strip()
        mark = suffix.strip()
        if not raw:
            return mark[:300]
        if raw.endswith(mark):
            return raw[:300]
        return f"{raw}{suffix}"[:300]

    def duplicate_training(src):
        return Training(
            title=copy_suffix(src.title, " (복사)"),
            title_en=copy_suffix(src.title_en or src.title, " (copy)"),
            start_date=src.start_date,
            end_date=src.end_date,
            instructor=src.instructor or "",
            unit_price_krw=src.unit_price_krw or 0,
            learner_count=int(src.learner_count or 0),
            session_no=int(src.session_no or 0),
            learners=src.learners or "",
        )

    def assert_training_period(row, year, half):
        if not training_in_period(row, year, half):
            raise ValueError("period")

    def training_headcount(training):
        n = int(getattr(training, "learner_count", 0) or 0)
        if n:
            return n
        grouped, unknown = parse_training_learners(getattr(training, "learners", "") or "")
        return sum(len(people) for people in grouped.values()) + len(unknown)

    def headcount_from_text(text):
        blob = str(text or "").strip()
        if not blob:
            return 0
        found = HEADCOUNT_RE.findall(blob)
        if found:
            return max(int(found[-1]), 1)
        return 1

    def headcount_from_people(people):
        extracted = []
        blobs = []
        for person in people or []:
            blob = " ".join(str(person.get(key) or "") for key in ("name", "email")).strip()
            blobs.append(blob)
            found = HEADCOUNT_RE.findall(blob)
            extracted.append(int(found[-1]) if found else None)
        if not extracted:
            return 0
        if all(n is not None for n in extracted):
            uniq = set(extracted)
            if len(uniq) == 1:
                n = extracted[0]
                if n == 1:
                    return len(extracted)
                if len(set(blobs)) == 1:
                    return n
                return sum(extracted)
            return sum(extracted)
        return len(extracted)

    def entity_headcount_map(training):
        grouped, _ = parse_training_learners(getattr(training, "learners", "") or "")
        return {code: headcount_from_people(people) for code, people in grouped.items()}

    def billed_qty_for_entity(training, entity_code="", people=None, fallback=1):
        code = str(entity_code or "").upper()
        if people is None:
            people = learners_for_entity(training, code) if training and code else []
        n = headcount_from_people(people)
        if n > 0:
            return n
        if training and code:
            grouped, unknown = parse_training_learners(getattr(training, "learners", "") or "")
            if set(grouped.keys()) == {code} and not unknown:
                total = int(getattr(training, "learner_count", 0) or 0)
                if total > 0:
                    return total
        try:
            fb = int(fallback or 0)
        except (TypeError, ValueError):
            fb = 0
        return max(fb, 1)

    def apply_training_headcounts(db, invoice):
        changed = False
        code = entity_code_of(invoice)
        for item in invoice.items or []:
            if not item.training_id:
                continue
            training = db.get(Training, item.training_id)
            if not training:
                continue
            people = load_roster(item) or learners_for_entity(training, code)
            qty = billed_qty_for_entity(training, code, people, fallback=item.qty)
            unit = Decimal(str(item.unit_price_krw or training.unit_price_krw or 0))
            amount = Decimal(qty) * unit
            if item.qty != qty or item.amount_krw != amount:
                item.qty = qty
                item.unit_price_krw = unit
                item.amount_krw = amount
                changed = True
        if changed:
            apply_invoice_totals(invoice)
            invoice.updated_at = utcnow()
        return changed

    def training_title_en(training):
        return ((getattr(training, "title_en", "") or "") or training.title or "").strip()

    def parse_training_learners(raw):
        grouped = {}
        unknown = []
        for line in str(raw or "").replace("\r", "").splitlines():
            text = line.strip()
            if not text:
                continue
            code, name, email = parse_person(text)
            if not code:
                unknown.append(text)
                continue
            grouped.setdefault(code, [])
            grouped[code].append({"name": name, "email": email})
        return grouped, unknown

    def learners_by_code_map(training):
        grouped, _ = parse_training_learners(getattr(training, "learners", "") or "")
        return {code: roster_as_text(people) for code, people in grouped.items()}

    def learners_for_entity(training, code):
        if not training or not code:
            return []
        grouped, _ = parse_training_learners(training.learners)
        return grouped.get(str(code).upper(), [])

    def entity_code_of(invoice):
        sub = getattr(invoice, "subsidiary", None)
        return (sub.code or "").upper() if sub else ""

    def roster_for_item(item, entity_code=""):
        people = load_roster(item)
        if people:
            return people
        tid = getattr(item, "training_id", None)
        if not tid:
            return []
        sess = object_session(item)
        training = sess.get(Training, tid) if sess else None
        return learners_for_entity(training, entity_code)

    def attach_training_learners(db, inv):
        code = entity_code_of(inv)
        changed = False
        for item in inv.items or []:
            training = db.get(Training, item.training_id) if item.training_id else None
            if training and not load_roster(item):
                people = learners_for_entity(training, code)
                if people:
                    item.learners = roster_as_text(people)
                    item.learner_roster = dump_roster(people)
                    names = [p["name"] for p in people if p.get("name")]
                    item.learner_name = names[0] if len(names) == 1 else ""
                    changed = True
        if apply_training_headcounts(db, inv):
            changed = True
        return changed

    def invoice_entity_label(invoice):
        sub = getattr(invoice, "subsidiary", None)
        lang = session.get("lang", "ko")
        billed = (getattr(invoice, "billed_name", None) or "").strip()
        name_ko = (getattr(sub, "name_ko", None) or "").strip() if sub else ""
        name_en = (getattr(sub, "name_en", None) or "").strip() if sub else ""
        if lang == "en":
            return billed or name_en or name_ko
        return name_ko or billed or name_en

    def invoice_roster(invoice):
        code = entity_code_of(invoice)
        entity = invoice_entity_label(invoice)
        rows = []
        for item in invoice.items or []:
            program = (item.description or invoice.education_name or "").strip()
            if item.training_id:
                sess = object_session(item) or object_session(invoice)
                training = sess.get(Training, item.training_id) if sess else None
                if training:
                    program = (training.title or training.title_en or program).strip()
            for person in roster_for_item(item, code):
                rows.append(
                    {
                        "program": program,
                        "entity": entity,
                        "entity_code": code,
                        "name": person.get("name") or "",
                        "email": person.get("email") or "",
                    }
                )
        return rows

    def latest_fx(db, training=None):
        q = db.query(Invoice)
        if training and getattr(training, "id", None):
            row = (
                q.filter(Invoice.training_id == training.id)
                .order_by(Invoice.id.desc())
                .first()
            )
            if row:
                return row.currency, row.exchange_rate, row.rate_date
        row = q.order_by(Invoice.id.desc()).first()
        if row:
            return row.currency, row.exchange_rate, row.rate_date
        return "USD", "", date.today()

    def training_form_extras(db, row=None):
        currency, rate, rate_date = latest_fx(db, row)
        return {
            "fx_currency": currency or "USD",
            "fx_rate": f"{float(rate):.2f}" if rate not in (None, "") else "",
            "fx_rate_date": (rate_date or date.today()).strftime("%Y-%m-%d") if hasattr(rate_date, "strftime") else str(rate_date or date.today())[:10],
            "learner_count_value": training_headcount(row) if row else "",
            "session_no_value": training_session(row) if row else "",
        }

    def parse_bulk_fx(form):
        try:
            rate = _as_rate(form.get("exchange_rate") or 0)
        except (TypeError, ValueError):
            rate = 0
        currency = (form.get("currency") or "USD").upper()
        if currency not in ("USD", "EUR"):
            currency = "USD"
        rate_date = _as_date(form.get("rate_date") or date.today())
        document_date = _as_date(form.get("document_date") or date.today())
        return currency, rate, rate_date, document_date

    def issued_training_ids(db, subsidiary_id, training_ids):
        if not training_ids:
            return set()
        item_rows = (
            db.query(InvoiceItem.training_id)
            .join(Invoice)
            .filter(
                Invoice.subsidiary_id == subsidiary_id,
                Invoice.status != "draft",
                InvoiceItem.training_id.in_(training_ids),
            )
            .all()
        )
        header_rows = (
            db.query(Invoice.training_id)
            .filter(
                Invoice.subsidiary_id == subsidiary_id,
                Invoice.status != "draft",
                Invoice.training_id.in_(training_ids),
            )
            .all()
        )
        out = {row[0] for row in item_rows if row[0]}
        out.update(row[0] for row in header_rows if row[0])
        return out

    def replaceable_drafts(db, subsidiary_id, year, half, training_ids):
        drafts = (
            db.query(Invoice)
            .filter(
                Invoice.subsidiary_id == subsidiary_id,
                Invoice.year == year,
                Invoice.half == half,
                Invoice.status == "draft",
            )
            .order_by(Invoice.id.asc())
            .all()
        )
        selected = set(training_ids)
        found = []
        for inv in drafts:
            item_tids = {it.training_id for it in (inv.items or []) if it.training_id}
            if inv.training_id:
                item_tids.add(inv.training_id)
            if item_tids and item_tids <= selected:
                found.append(inv)
        return found

    def bulk_invoices_from_trainings(db, trainings, form):
        currency, rate, rate_date, document_date = parse_bulk_fx(form)
        if rate <= 0:
            return None
        buckets = {}
        unknown = []
        subs_by_code = {(row.code or "").upper(): row for row in db.query(Subsidiary).all()}
        for training in trainings:
            grouped, bad = parse_training_learners(training.learners)
            unknown.extend(bad)
            if not grouped:
                continue
            year = training.start_date.year
            half = half_from_date(training.start_date)
            for code, people in grouped.items():
                sub = subs_by_code.get(code)
                if not sub:
                    unknown.append(code)
                    continue
                buckets.setdefault((sub.id, year, half), []).append((training, people))
        if not buckets:
            return 0, 0, 0, list(dict.fromkeys(unknown)), True
        created = updated = skipped = 0
        for (sub_id, year, half), lines in buckets.items():
            tid_list = list(dict.fromkeys(training.id for training, _ in lines))
            blocked = issued_training_ids(db, sub_id, tid_list)
            pending = [(training, people) for training, people in lines if training.id not in blocked]
            if not pending:
                skipped += 1
                continue
            pending_ids = [training.id for training, _ in pending]
            drafts = replaceable_drafts(db, sub_id, year, half, pending_ids)
            if drafts:
                inv = drafts[0]
                for extra in drafts[1:]:
                    db.delete(extra)
                inv.items.clear()
                db.flush()
                updated += 1
            else:
                inv_no, seq = next_invoice_no(db, year, half)
                first = pending[0][0]
                inv = Invoice(
                    invoice_no=inv_no,
                    year=year,
                    half=half,
                    seq=seq,
                    subsidiary_id=sub_id,
                    training_id=None,
                    education_name=training_title_en(first),
                    period_start=first.start_date,
                    period_end=first.end_date,
                    instructor=first.instructor,
                    qty=1,
                    unit_price_krw=first.unit_price_krw,
                    amount_krw=0,
                    currency=currency,
                    exchange_rate=rate,
                    rate_date=rate_date,
                    amount_fx=0,
                    vat_rate=0.0,
                    status="draft",
                    document_date=document_date,
                )
                db.add(inv)
                db.flush()
                created += 1
            inv.currency = currency
            inv.exchange_rate = rate
            inv.rate_date = rate_date
            inv.document_date = document_date
            inv.year = year
            inv.half = half
            inv.updated_at = utcnow()
            for training, people in pending:
                inv.items.append(invoice_item_from_training(training, people))
            apply_invoice_header_from_items(inv)
            sub = db.get(Subsidiary, sub_id)
            log_action(
                db,
                "invoice",
                inv.invoice_no,
                "BULK_FROM_TRAININGS",
                f"{sub.code if sub else sub_id} programs={len(pending)}",
            )
        return created, updated, skipped, list(dict.fromkeys(unknown)), False

    def flash_auto_invoices(result):
        if result is None:
            flash(t("auto_invoice_need_rate"), "danger")
            return
        created, updated, skipped, unknown, empty = result
        if empty and not created and not updated:
            flash(t("bulk_no_learners"), "warning")
            if unknown:
                flash(f"{t('auto_invoice_unknown')}: {', '.join(unknown)}", "warning")
            return
        bits = []
        if created:
            bits.append(f"{t('auto_invoice_created')} {created}")
        if updated:
            bits.append(f"{t('auto_invoice_updated')} {updated}")
        if bits:
            flash(" · ".join(bits), "success")
        elif not skipped:
            flash(t("bulk_none"), "warning")
        if skipped:
            flash(t("auto_invoice_skipped"), "warning")
        if unknown:
            flash(f"{t('auto_invoice_unknown')}: {', '.join(unknown)}", "warning")

    def training_form_dates(year, half, row=None):
        start, end = half_bounds(year, half)
        default_start, default_end = default_dates_for_half(year, half)
        return {
            "period_start": start.strftime("%Y-%m-%d"),
            "period_end": end.strftime("%Y-%m-%d"),
            "default_start": (row.start_date.strftime("%Y-%m-%d") if row and row.start_date else default_start.strftime("%Y-%m-%d")),
            "default_end": (row.end_date.strftime("%Y-%m-%d") if row and row.end_date else default_end.strftime("%Y-%m-%d")),
        }

    @app.route("/trainings/new", methods=["GET", "POST"])
    @admin_required
    def training_new():
        year = date.today().year
        half = half_from_date(date.today()) or 1
        return redirect(url_for("training_new_period", year=year, half=half))

    @app.route("/trainings/<int:year>/h<int:half>/new", methods=["GET", "POST"])
    @admin_required
    def training_new_period(year, half):
        year, half = parse_period_pair(year, half)
        db = Session()
        ctx = period_ctx(year, half, "trainings")
        if request.method == "POST":
            try:
                row = Training(
                    title="",
                    title_en="",
                    start_date=default_dates_for_half(year, half)[0],
                    end_date=default_dates_for_half(year, half)[1],
                    instructor="",
                    unit_price_krw=0,
                )
                save_training(row, request.form)
                assert_training_period(row, year, half)
                db.add(row)
                db.flush()
                log_action(db, "training", row.title, "CREATE", row.instructor)
                db.commit()
                flash(t("saved"), "success")
                return redirect(url_for("trainings_period", year=year, half=half))
            except ValueError:
                db.rollback()
                flash(t("training_wrong_half"), "danger")
            except Exception:
                db.rollback()
                flash(t("required"), "danger")
        extras = training_form_extras(db)
        extras.update(training_form_dates(year, half))
        return render_template("trainings/form.html", row=None, **ctx, **extras)

    @app.route("/trainings/<int:tid>/edit", methods=["GET", "POST"])
    @admin_required
    def training_edit(tid):
        db = Session()
        row = db.get(Training, tid)
        if not row:
            return redirect(url_for("trainings"))
        year = row.start_date.year if row.start_date else date.today().year
        half = half_from_date(row.start_date) or 1
        return redirect(url_for("training_edit_period", year=year, half=half, tid=tid))

    @app.route("/trainings/<int:year>/h<int:half>/<int:tid>/edit", methods=["GET", "POST"])
    @admin_required
    def training_edit_period(year, half, tid):
        year, half = parse_period_pair(year, half)
        db = Session()
        row = db.get(Training, tid)
        if not row or not training_in_period(row, year, half):
            flash(t("not_found"), "danger")
            return redirect(url_for("trainings_period", year=year, half=half))
        ctx = period_ctx(year, half, "trainings")
        if request.method == "POST":
            try:
                save_training(row, request.form)
                assert_training_period(row, year, half)
                log_action(db, "training", row.id, "UPDATE", row.title)
                db.commit()
                flash(t("saved"), "success")
                return redirect(url_for("trainings_period", year=year, half=half))
            except ValueError:
                db.rollback()
                flash(t("training_wrong_half"), "danger")
            except Exception:
                db.rollback()
                flash(t("required"), "danger")
        extras = training_form_extras(db, row)
        extras.update(training_form_dates(year, half, row))
        return render_template("trainings/form.html", row=row, **ctx, **extras)

    @app.route("/trainings/<int:tid>/copy", methods=["POST"], endpoint="training_copy")
    @admin_required
    def training_copy(tid):
        db = Session()
        src = db.get(Training, tid)
        year = request.form.get("year", type=int)
        half = request.form.get("half", type=int)
        if src and not (year and half in (1, 2)):
            year = src.start_date.year if src.start_date else date.today().year
            half = half_from_date(src.start_date) or 1
        if year and half in (1, 2):
            year, half = parse_period_pair(year, half)
            back = url_for("trainings_period", year=year, half=half)
        else:
            back = url_for("trainings")
        if not src or (year and half in (1, 2) and not training_in_period(src, year, half)):
            flash(t("not_found"), "danger")
            return redirect(back)
        row = duplicate_training(src)
        db.add(row)
        db.flush()
        log_action(db, "training", row.id, "COPY", f"from={src.id};{src.title}")
        db.commit()
        flash(t("training_copied"), "success")
        copy_year = row.start_date.year if row.start_date else year
        copy_half = half_from_date(row.start_date) or half or 1
        return redirect(url_for("training_edit_period", year=copy_year, half=copy_half, tid=row.id))

    @app.route("/trainings/<int:tid>/delete", methods=["POST"])
    @admin_required
    def training_delete(tid):
        db = Session()
        row = db.get(Training, tid)
        year = request.form.get("year", type=int)
        half = request.form.get("half", type=int)
        if row:
            year = year or (row.start_date.year if row.start_date else date.today().year)
            half = half or half_from_date(row.start_date) or 1
            linked = (
                db.query(Invoice).filter_by(training_id=tid).count()
                or db.query(InvoiceItem).filter_by(training_id=tid).count()
            )
            if linked:
                flash(t("cannot_delete"), "danger")
            else:
                db.delete(row)
                db.commit()
                flash(t("saved"), "success")
        if year and half in (1, 2):
            return redirect(url_for("trainings_period", year=year, half=half))
        return redirect(url_for("trainings"))

    @app.route("/trainings/bulk-invoices", methods=["POST"])
    @admin_required
    def training_bulk_invoices():
        db = Session()
        year = request.form.get("year", type=int)
        half = request.form.get("half", type=int)
        back = url_for("trainings_period", year=year, half=half) if year and half in (1, 2) else url_for("trainings")
        ids = []
        for value in request.form.getlist("training_ids"):
            if str(value).isdigit():
                ids.append(int(value))
        if not ids:
            flash(t("bulk_need_training"), "danger")
            return redirect(back)
        rows = (
            db.query(Training)
            .filter(Training.id.in_(ids))
            .order_by(Training.start_date.asc(), Training.id.asc())
            .all()
        )
        if year and half in (1, 2):
            rows = [row for row in rows if training_in_period(row, year, half)]
        try:
            result = bulk_invoices_from_trainings(db, rows, request.form)
            if result is None:
                db.rollback()
                flash_auto_invoices(result)
                return redirect(back)
            db.commit()
            flash_auto_invoices(result)
            created, updated, *_rest = result
            if created or updated:
                if year and half in (1, 2):
                    return redirect(url_for("invoices_period", year=year, half=half))
                return redirect(url_for("invoices"))
        except Exception:
            db.rollback()
            flash(t("required"), "danger")
        return redirect(back)

    @app.route("/trainings/learners-template")
    @admin_required
    def training_learners_template():
        wb = Workbook()
        ws = wb.active
        ws.title = "learners"
        ws.append(["법인코드", "학습자 이름", "이메일"])
        ws.append(["02VN01", "Nguyen Van A", "nguyen@company.com"])
        bio = BytesIO()
        wb.save(bio)
        bio.seek(0)
        return send_file(
            bio,
            as_attachment=True,
            download_name="training_learners_template.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.route("/trainings/entity-codes")
    @admin_required
    def training_entity_codes():
        if not ENTITY_CODES_XLSX.exists():
            abort(404)
        return send_file(
            ENTITY_CODES_XLSX,
            as_attachment=True,
            download_name="overseas_entity_codes.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.route("/trainings/<int:year>/h<int:half>/<int:tid>/learners", methods=["POST"])
    @admin_required
    def training_learners_upload(year, half, tid):
        year, half = parse_period_pair(year, half)
        db = Session()
        row = db.get(Training, tid)
        back = url_for("training_edit_period", year=year, half=half, tid=tid)
        if not row or not training_in_period(row, year, half):
            flash(t("not_found"), "danger")
            return redirect(url_for("trainings_period", year=year, half=half))
        f = request.files.get("file")
        if not f or not allowed_file(f.filename):
            flash(t("invalid_file"), "danger")
            return redirect(back)
        try:
            table = load_table(f)
        except Exception:
            flash(t("upload_fail"), "danger")
            return redirect(back)
        existing = [ln for ln in str(row.learners or "").splitlines() if ln.strip()]
        added = 0
        for item in table:
            code = str(norm_key(item, "법인코드", "code", "subsidiary_code")).strip().upper()
            name = str(norm_key(item, "학습자 이름", "learner_name", "name")).strip()
            email = str(norm_key(item, "이메일", "email")).strip()
            if not (code or name):
                continue
            bits = [part for part in (code, name, email) if part]
            existing.append(", ".join(bits))
            added += 1
        row.learners = "\n".join(existing)
        grouped, unknown = parse_training_learners(row.learners)
        row.learner_count = sum(len(people) for people in grouped.values()) + len(unknown)
        row.updated_at = utcnow()
        log_action(db, "training", row.id, "LEARNERS_UPLOAD", f"added={added}")
        db.commit()
        flash(t("learner_excel_ok").replace("{n}", str(added)), "success")
        return redirect(back)

    @app.route("/api/trainings/<int:tid>")
    @admin_required
    def api_training(tid):
        db = Session()
        row = db.get(Training, tid)
        if not row:
            return {"ok": False}, 404
        return {
            "ok": True,
            "title": row.title,
            "title_en": getattr(row, "title_en", "") or row.title,
            "start_date": row.start_date.strftime("%Y-%m-%d"),
            "end_date": row.end_date.strftime("%Y-%m-%d"),
            "instructor": row.instructor,
            "unit_price_krw": format(Decimal(str(row.unit_price_krw or 0)).quantize(MONEY_CENTS, rounding=ROUND_HALF_UP), "f"),
        }

    # ---------- invoices ----------
    @app.route("/invoices")
    @login_required
    def invoices():
        year = request.args.get("year", type=int)
        half = request.args.get("half", type=int)
        if year and half in (1, 2):
            args = request.args.to_dict(flat=True)
            args.pop("year", None)
            args.pop("half", None)
            return redirect(url_for("invoices_period", year=year, half=half, **args))
        return render_period_hub("invoices")

    @app.route("/invoices/<int:year>/h<int:half>")
    @login_required
    def invoices_period(year, half):
        year, half = parse_period_pair(year, half)
        db = Session()
        user = current_user()
        q = filtered_invoices(db, user, year=year, half=half)
        rows = q.all()
        subs = db.query(Subsidiary).order_by(Subsidiary.code).all() if user.role == "admin" else []
        extras = training_form_extras(db) if user.role == "admin" else {}
        entity_opts = subsidiary_filter_options(db) if user.role == "admin" else {}
        ctx = period_ctx(year, half, "invoices")
        return render_template(
            "invoices/list.html",
            rows=rows,
            years=[year],
            subs=subs,
            regions=REGIONS,
            filters={
                "year": str(year),
                "half": str(half),
                "status": request.args.get("status", ""),
                "subsidiary": request.args.get("subsidiary", ""),
                "q": request.args.get("q", ""),
                "company": entity_opts.get("company", ""),
                "region": entity_opts.get("region", ""),
                "country": entity_opts.get("country", ""),
                "companies": entity_opts.get("companies", []),
                "countries": entity_opts.get("countries", []),
            },
            **ctx,
            **extras,
        )

    @app.route("/invoices/export")
    @login_required
    def invoices_export():
        db = Session()
        user = current_user()
        rows = filtered_invoices(db, user).all()
        buf = StringIO()
        w = csv.writer(buf)
        include_krw = user.role == "admin"
        headers = [
            "invoice_no",
            "year",
            "half",
            "status",
            "entity_code",
            "entity_name_en",
            "education_name",
            "period_start",
            "period_end",
            "instructor",
            "qty",
        ]
        if include_krw:
            headers.extend(["unit_price_krw", "amount_krw"])
        headers.extend(
            [
                "currency",
                "exchange_rate",
                "rate_date",
                "amount_fx",
                "vat_rate",
                "document_date",
                "issued_at",
                "acknowledged_at",
                "acknowledged_by",
                "payment_date",
                "paid_memo",
                "updated_at",
            ]
        )
        w.writerow(headers)
        for i in rows:
            values = [
                i.invoice_no,
                i.year,
                f"{i.half:02d}",
                i.status,
                i.subsidiary.code,
                i.subsidiary.name_en,
                i.education_name,
                i.period_start.strftime("%Y-%m-%d"),
                i.period_end.strftime("%Y-%m-%d"),
                i.instructor,
                i.qty,
            ]
            if include_krw:
                values.extend([i.unit_price_krw, i.amount_krw])
            values.extend(
                [
                    i.currency,
                    f"{float(i.exchange_rate):.2f}",
                    i.rate_date.strftime("%Y-%m-%d"),
                    f"{float(i.amount_fx):.2f}",
                    i.vat_rate,
                    i.document_date.strftime("%Y-%m-%d"),
                    i.issued_at.strftime("%Y-%m-%d %H:%M") if i.issued_at else "",
                    i.acknowledged_at.strftime("%Y-%m-%d %H:%M") if i.acknowledged_at else "",
                    i.acknowledged_by or "",
                    i.payment_date.strftime("%Y-%m-%d") if i.payment_date else "",
                    i.paid_memo or "",
                    i.updated_at.strftime("%Y-%m-%d %H:%M") if i.updated_at else "",
                ]
            )
            w.writerow(values)
        data = ("\ufeff" + buf.getvalue()).encode("utf-8")
        return Response(
            data,
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=pgu_invoices.csv"},
        )

    def fill_invoice_from_form(db, inv, form, is_new=False):
        sub_id = form.get("subsidiary_id", type=int)
        sub = db.get(Subsidiary, sub_id)
        if not sub:
            raise ValueError("subsidiary")
        inv.subsidiary_id = sub.id
        inv.currency = (form.get("currency") or "USD").upper()
        if inv.currency not in ("USD", "EUR"):
            inv.currency = "USD"
        inv.exchange_rate = _as_rate(form.get("exchange_rate") or 0)
        inv.rate_date = _as_date(form.get("rate_date") or date.today())
        inv.document_date = _as_date(form.get("document_date") or date.today())
        inv.vat_rate = 0.0

        titles = form.getlist("item_education_name")
        instructors = form.getlist("item_instructor")
        starts = form.getlist("item_period_start")
        ends = form.getlist("item_period_end")
        qtys = form.getlist("item_qty")
        units = form.getlist("item_unit_price_krw")
        learners_list = form.getlist("item_learners")
        training_ids = form.getlist("item_training_id")

        programs = []
        for i, raw_title in enumerate(titles):
            title = (raw_title or "").strip()
            if not title:
                continue
            qty = _as_int(qtys[i] if i < len(qtys) else 1, default=1) or 1
            unit = _as_money(units[i] if i < len(units) else 0)
            raw_learners = learners_list[i] if i < len(learners_list) else ""
            people = parse_people_lines(raw_learners)
            tid_raw = training_ids[i] if i < len(training_ids) else ""
            tid = int(tid_raw) if str(tid_raw).isdigit() else None
            training = db.get(Training, tid) if tid else None
            if not people and training:
                people = learners_for_entity(training, sub.code)
            if training:
                qty = billed_qty_for_entity(training, sub.code, people, fallback=qty)
            names = [p["name"] for p in people if p.get("name")]
            ps = _as_date(starts[i] if i < len(starts) and starts[i] else date.today())
            pe = _as_date(ends[i] if i < len(ends) and ends[i] else ps)
            instructor = (instructors[i] if i < len(instructors) else "") or ""
            programs.append(
                {
                    "title": title,
                    "instructor": instructor.strip(),
                    "start": ps,
                    "end": pe,
                    "qty": qty,
                    "unit": unit,
                    "learners": roster_as_text(people),
                    "learner_name": names[0] if len(names) == 1 else "",
                    "learner_roster": dump_roster(people),
                    "training_id": tid,
                }
            )
        if not programs:
            raise ValueError("programs")

        if not is_new:
            inv.items.clear()
            db.flush()
        for prog in programs:
            inv.items.append(
                InvoiceItem(
                    training_id=prog["training_id"],
                    learner_name=prog["learner_name"],
                    learners=prog["learners"],
                    learner_roster=prog.get("learner_roster") or "",
                    description=prog["title"],
                    instructor=prog["instructor"],
                    period_start=prog["start"],
                    period_end=prog["end"],
                    qty=prog["qty"],
                    unit_price_krw=prog["unit"],
                    amount_krw=prog["qty"] * prog["unit"],
                )
            )

        titles_clean = [p["title"] for p in programs]
        if len(titles_clean) == 1:
            inv.education_name = titles_clean[0]
        else:
            joined = " / ".join(titles_clean)
            inv.education_name = joined if len(joined) <= 300 else f"{titles_clean[0]} (+{len(titles_clean) - 1})"
        inv.period_start = min(p["start"] for p in programs)
        inv.period_end = max(p["end"] for p in programs)
        inv.instructor = ", ".join(dict.fromkeys(p["instructor"] for p in programs if p["instructor"]))
        unique_tids = list(dict.fromkeys(p["training_id"] for p in programs if p["training_id"]))
        inv.training_id = unique_tids[0] if len(unique_tids) == 1 else None
        force_year = form.get("year", type=int)
        force_half = form.get("half", type=int)
        if force_year and force_half in (1, 2):
            inv.year = force_year
            inv.half = force_half
        else:
            inv.year = inv.period_start.year
            inv.half = half_from_date(inv.period_start)
        apply_invoice_totals(inv)
        if is_new:
            inv.invoice_no, inv.seq = next_invoice_no(db, inv.year, inv.half)
            inv.status = "draft"
            db.add(inv)
        inv.updated_at = utcnow()

    def program_rows_from_invoice(row):
        items = list(row.items or [])
        if not items:
            return [
                {
                    "training_id": row.training_id or "",
                    "education_name": row.education_name or "",
                    "instructor": row.instructor or "",
                    "period_start": row.period_start.strftime("%Y-%m-%d") if row.period_start else "",
                    "period_end": row.period_end.strftime("%Y-%m-%d") if row.period_end else "",
                    "qty": row.qty or 1,
                    "unit_price_krw": row.unit_price_krw or 0,
                    "learners": "",
                }
            ]
        if any(getattr(it, "period_start", None) for it in items):
            rows = []
            for it in items:
                ps = it.period_start or row.period_start
                pe = it.period_end or row.period_end
                rows.append(
                    {
                        "training_id": it.training_id or "",
                        "education_name": it.description or row.education_name,
                        "instructor": it.instructor or row.instructor or "",
                        "period_start": ps.strftime("%Y-%m-%d") if ps else "",
                        "period_end": pe.strftime("%Y-%m-%d") if pe else "",
                        "qty": it.qty or 1,
                        "unit_price_krw": it.unit_price_krw or 0,
                        "learners": roster_as_text(roster_for_item(it, entity_code_of(row))),
                    }
                )
            return rows
        from collections import OrderedDict

        groups = OrderedDict()
        for it in items:
            key = (it.description or row.education_name, it.unit_price_krw)
            g = groups.setdefault(
                key,
                {"qty": 0, "people": [], "unit": it.unit_price_krw, "desc": it.description or row.education_name},
            )
            g["qty"] += it.qty or 1
            g["people"].extend(roster_for_item(it, entity_code_of(row)))
        return [
            {
                "training_id": row.training_id or "",
                "education_name": g["desc"],
                "instructor": row.instructor or "",
                "period_start": row.period_start.strftime("%Y-%m-%d") if row.period_start else "",
                "period_end": row.period_end.strftime("%Y-%m-%d") if row.period_end else "",
                "qty": g["qty"],
                "unit_price_krw": g["unit"],
                "learners": roster_as_text(g["people"]),
            }
            for g in groups.values()
        ]

    def trainings_payload(trains):
        rows = []
        for tr in trains:
            by_code = learners_by_code_map(tr)
            counts_by_code = entity_headcount_map(tr)
            rows.append(
                {
                    "id": tr.id,
                    "training_id": tr.id,
                    "education_name": training_title_en(tr),
                    "education_name_ko": tr.title,
                    "instructor": tr.instructor,
                    "period_start": tr.start_date.strftime("%Y-%m-%d"),
                    "period_end": tr.end_date.strftime("%Y-%m-%d"),
                    "qty": 1,
                    "learner_count": int(getattr(tr, "learner_count", 0) or 0),
                    "year": tr.start_date.year if tr.start_date else 0,
                    "half": half_from_date(tr.start_date) if tr.start_date else 0,
                    "session_no": training_session(tr),
                    "counts_by_code": counts_by_code,
                    "unit_price_krw": tr.unit_price_krw,
                    "learners": "",
                    "learners_by_code": by_code,
                }
            )
        return rows

    @app.route("/invoices/new", methods=["GET", "POST"])
    @admin_required
    def invoice_new():
        year = date.today().year
        half = half_from_date(date.today()) or 1
        return redirect(url_for("invoice_new_period", year=year, half=half))

    @app.route("/invoices/<int:year>/h<int:half>/new", methods=["GET", "POST"])
    @admin_required
    def invoice_new_period(year, half):
        year, half = parse_period_pair(year, half)
        db = Session()
        ctx = period_ctx(year, half, "invoices")
        if request.method == "POST":
            try:
                inv = Invoice(
                    invoice_no="TEMP",
                    year=year,
                    half=half,
                    seq=0,
                    subsidiary_id=0,
                    education_name="",
                    period_start=default_dates_for_half(year, half)[0],
                    period_end=default_dates_for_half(year, half)[1],
                    qty=1,
                    unit_price_krw=0,
                    amount_krw=0,
                    currency="USD",
                    exchange_rate=1,
                    rate_date=date.today(),
                    amount_fx=0,
                    document_date=date.today(),
                )
                fill_invoice_from_form(db, inv, request.form, is_new=True)
                inv.year = year
                inv.half = half
                log_action(db, "invoice", inv.invoice_no, "CREATE", inv.education_name)
                db.commit()
                flash(t("saved"), "success")
                return redirect(url_for("invoice_detail", iid=inv.id))
            except Exception:
                db.rollback()
                flash(t("required"), "danger")
        subs = db.query(Subsidiary).filter_by(status="active").order_by(Subsidiary.code).all()
        trains = trainings_for_period(db, year, half)
        extras = training_form_extras(db)
        entity_opts = subsidiary_filter_options(db)
        return render_template(
            "invoices/form.html",
            row=None,
            subs=subs,
            trains=trains,
            catalog=trainings_payload(trains),
            program_rows=[],
            default_currency=extras["fx_currency"],
            default_rate=extras["fx_rate"],
            default_rate_date=extras["fx_rate_date"],
            regions=REGIONS,
            entity_companies=entity_opts["companies"],
            entity_countries=entity_opts["countries"],
            **ctx,
        )

    @app.route("/invoices/<int:iid>/edit", methods=["GET", "POST"])
    @admin_required
    def invoice_edit(iid):
        db = Session()
        row = db.get(Invoice, iid)
        if not row:
            flash(t("not_found"), "danger")
            return redirect(url_for("invoices"))
        year = row.year if row.year else date.today().year
        half = row.half if row.half in (1, 2) else (half_from_date(row.period_start) or 1)
        ctx = period_ctx(year, half, "invoices")
        if request.method == "POST":
            try:
                fill_invoice_from_form(db, row, request.form, is_new=False)
                row.year = year
                row.half = half
                if row.status != "draft":
                    rebuild_pdf(row)
                log_action(db, "invoice", row.invoice_no, "UPDATE", f"status={row.status}")
                db.commit()
                flash(t("saved"), "success")
                return redirect(url_for("invoice_detail", iid=row.id))
            except Exception:
                db.rollback()
                flash(t("required"), "danger")
        subs = db.query(Subsidiary).order_by(Subsidiary.code).all()
        trains = trainings_for_period(db, year, half)
        if attach_training_learners(db, row):
            db.commit()
        entity_opts = subsidiary_filter_options(db)
        return render_template(
            "invoices/form.html",
            row=row,
            subs=subs,
            trains=trains,
            catalog=trainings_payload(trains),
            program_rows=program_rows_from_invoice(row),
            default_rate_date=date.today().strftime("%Y-%m-%d"),
            regions=REGIONS,
            entity_companies=entity_opts["companies"],
            entity_countries=entity_opts["countries"],
            **ctx,
        )

    @app.route("/invoices/<int:iid>")
    @login_required
    def invoice_detail(iid):
        db = Session()
        user = current_user()
        row = db.get(Invoice, iid)
        if not row:
            flash(t("not_found"), "danger")
            return redirect(url_for("invoices"))
        if user.role != "admin" and row.subsidiary_id != user.subsidiary_id:
            flash(t("no_permission"), "danger")
            return redirect(url_for("invoices"))
        if attach_training_learners(db, row):
            db.commit()
        logs = (
            db.query(AuditLog)
            .filter(AuditLog.entity_type == "invoice", AuditLog.entity_id == row.invoice_no)
            .order_by(AuditLog.created_at.desc())
            .all()
        )
        return render_template(
            "invoices/detail.html",
            row=row,
            logs=logs,
            roster=invoice_roster(row),
        )

    def parse_selected_invoice_ids(form):
        ids = []
        seen = set()
        for raw in form.getlist("invoice_ids"):
            try:
                iid = int(raw)
            except (TypeError, ValueError):
                continue
            if iid in seen:
                continue
            seen.add(iid)
            ids.append(iid)
        return ids

    def invoice_pdf_files(row):
        paths = []
        if row.pdf_path:
            paths.append(Path(row.pdf_path))
        paths.append(invoice_pdf_path(row))
        seen = set()
        unique = []
        for path in paths:
            key = str(path.resolve()) if path else ""
            if not key or key in seen:
                continue
            seen.add(key)
            unique.append(path)
        return unique

    def unlink_paths(paths):
        for path in paths:
            try:
                if path.is_file():
                    path.unlink()
            except OSError:
                pass

    def delete_invoice_row(db, row):
        paths = invoice_pdf_files(row)
        log_action(db, "invoice", row.invoice_no, "DELETE", row.education_name)
        db.delete(row)
        return paths

    @app.route("/invoices/<int:iid>/delete", methods=["POST"])
    @admin_required
    def invoice_delete(iid):
        db = Session()
        row = db.get(Invoice, iid)
        if not row:
            flash(t("not_found"), "danger")
            return redirect(url_for("invoices"))
        back = invoice_list_url(row)
        paths = delete_invoice_row(db, row)
        db.commit()
        unlink_paths(paths)
        flash(t("invoice_deleted"), "success")
        return redirect(back)

    @app.route("/invoices/<int:iid>/compose/<kind>", methods=["GET"])
    @admin_required
    def invoice_compose(iid, kind):
        db = Session()
        row = db.get(Invoice, iid)
        if not row:
            return redirect(url_for("invoices"))
        if kind == "issue":
            if row.status == "draft":
                apply_training_headcounts(db, row)
                db.commit()
            action = url_for("invoice_send", iid=iid)
        elif kind == "remind":
            if row.status not in ("issued", "acknowledged"):
                flash(t("issued_only_remind"), "warning")
                return redirect(url_for("invoice_detail", iid=iid))
            action = url_for("invoice_remind", iid=iid)
        elif kind == "resend":
            if row.status == "draft":
                return redirect(url_for("invoice_detail", iid=iid))
            action = url_for("invoice_resend", iid=iid)
        else:
            flash(t("not_found"), "danger")
            return redirect(url_for("invoice_detail", iid=iid))
        if kind != "hq":
            to_list, cc_list = entity_mail_recipients(row.subsidiary)
            if not to_list and not cc_list:
                flash(t("no_email_enter"), "warning")
        return render_mail_compose(
            kind,
            [row],
            action,
            url_for("invoice_detail", iid=iid),
            fill=True,
        )

    def mark_invoice_issued(db, row, show_bank=None):
        apply_training_headcounts(db, row)
        snapshot_invoice_party(row)
        path = rebuild_pdf(row, show_bank=show_bank)
        if row.status == "draft":
            row.status = "issued"
            row.issued_at = utcnow()
            row.issued_by = current_user().username
            row.document_date = date.today()
        return path

    @app.route("/invoices/<int:iid>/issue", methods=["POST"])
    @admin_required
    def invoice_issue(iid):
        db = Session()
        row = db.get(Invoice, iid)
        if not row:
            return redirect(url_for("invoices"))
        if row.status != "draft":
            flash(t("issue_disabled"), "warning")
            return redirect(url_for("invoice_detail", iid=iid))
        mark_invoice_issued(db, row)
        log_action(db, "invoice", row.invoice_no, "ISSUE", current_user().username)
        db.commit()
        flash(t("issued_ok"), "success")
        return redirect(url_for("invoice_detail", iid=iid))

    @app.route("/invoices/<int:iid>/send", methods=["POST"])
    @admin_required
    def invoice_send(iid):
        db = Session()
        row = db.get(Invoice, iid)
        if not row:
            return redirect(url_for("invoices"))
        to_list, cc_list = parse_compose_recipients(request.form, row, "issue")
        if not to_list:
            flash(t("no_email"), "danger")
            return redirect(url_for("invoice_detail", iid=iid))
        if request.form.get("compose_ready") != "1":
            return redirect(url_for("invoice_compose", iid=iid, kind="issue"))
        was_draft = row.status == "draft"
        path = mark_invoice_issued(db, row, show_bank=parse_show_bank())
        mail = send_invoice_email(
            row,
            path,
            kind="issue",
            subject=request.form.get("mail_subject"),
            body_text=request.form.get("mail_body"),
            to_recipients=to_list,
            cc_recipients=cc_list,
        )
        if not flash_mail_result(mail, "mail_sent_ok", commit=False):
            invoice_no = row.invoice_no
            detail = mail_audit_detail(mail, row)
            db.rollback()
            log_action(db, "invoice", invoice_no, "SEND_FAIL", detail)
            db.commit()
            return redirect(url_for("invoice_detail", iid=iid))
        if was_draft:
            log_action(db, "invoice", row.invoice_no, "ISSUE", current_user().username)
        log_invoice_mail(db, row, "issue", mail)
        db.commit()
        return redirect(url_for("invoice_detail", iid=iid))

    @app.route("/invoices/<int:iid>/acknowledge", methods=["POST"])
    @login_required
    def invoice_ack(iid):
        db = Session()
        user = current_user()
        row = db.get(Invoice, iid)
        if not row:
            return redirect(url_for("invoices"))
        if user.role != "subsidiary" or row.subsidiary_id != user.subsidiary_id:
            flash(t("no_permission"), "danger")
            return redirect(url_for("invoice_detail", iid=iid))
        if row.status != "issued":
            return redirect(url_for("invoice_detail", iid=iid))
        row.status = "acknowledged"
        row.acknowledged_at = utcnow()
        row.acknowledged_by = user.username
        log_action(db, "invoice", row.invoice_no, "ACKNOWLEDGE", user.username)
        db.commit()
        flash(t("acked_ok"), "success")
        return redirect(url_for("invoice_detail", iid=iid))

    @app.route("/invoices/<int:iid>/paid", methods=["POST"])
    @admin_required
    def invoice_paid(iid):
        db = Session()
        row = db.get(Invoice, iid)
        if not row:
            return redirect(url_for("invoices"))
        if row.status == "draft":
            flash(t("issue_disabled"), "warning")
            return redirect(url_for("invoice_detail", iid=iid))
        if row.status == "paid":
            flash(t("already_paid"), "info")
            return redirect(url_for("invoice_detail", iid=iid))
        row.status = "paid"
        row.paid_at = utcnow()
        row.paid_by = current_user().username
        row.payment_date = _as_date(request.form.get("payment_date") or date.today())
        row.paid_memo = (request.form.get("paid_memo") or "").strip()
        log_action(db, "invoice", row.invoice_no, "PAID", f"{row.payment_date} {row.paid_memo}")
        db.commit()
        flash(t("paid_ok"), "success")
        return redirect(url_for("invoice_detail", iid=iid))

    @app.route("/invoices/<int:iid>/remind", methods=["POST"])
    @admin_required
    def invoice_remind(iid):
        db = Session()
        row = db.get(Invoice, iid)
        if not row or row.status not in ("issued", "acknowledged"):
            flash(t("issued_only_remind"), "warning")
            return redirect(url_for("invoice_detail", iid=iid) if row else url_for("invoices"))
        to_list, cc_list = parse_compose_recipients(request.form, row, "remind")
        if not to_list:
            flash(t("no_email"), "danger")
            return redirect(url_for("invoice_detail", iid=iid))
        if request.form.get("compose_ready") != "1":
            return redirect(url_for("invoice_compose", iid=iid, kind="remind"))
        path = rebuild_pdf(row, show_bank=parse_show_bank())
        mail = send_invoice_email(
            row,
            path,
            kind="remind",
            subject=request.form.get("mail_subject"),
            body_text=request.form.get("mail_body"),
            to_recipients=to_list,
            cc_recipients=cc_list,
        )
        flash_mail_result(mail, "remind_ok", commit=False)
        log_invoice_mail(db, row, "remind", mail)
        db.commit()
        return redirect(url_for("invoice_detail", iid=iid))

    @app.route("/invoices/<int:iid>/resend", methods=["POST"])
    @admin_required
    def invoice_resend(iid):
        db = Session()
        row = db.get(Invoice, iid)
        if not row or row.status == "draft":
            return redirect(url_for("invoices"))
        to_list, cc_list = parse_compose_recipients(request.form, row, "resend")
        if not to_list:
            flash(t("no_email"), "danger")
            return redirect(url_for("invoice_detail", iid=iid))
        if request.form.get("compose_ready") != "1":
            return redirect(url_for("invoice_compose", iid=iid, kind="resend"))
        path = rebuild_pdf(row, show_bank=parse_show_bank())
        mail = send_invoice_email(
            row,
            path,
            kind="resend",
            subject=request.form.get("mail_subject"),
            body_text=request.form.get("mail_body"),
            to_recipients=to_list,
            cc_recipients=cc_list,
        )
        flash_mail_result(mail, "mail_resent", commit=False)
        log_invoice_mail(db, row, "resend", mail)
        db.commit()
        return redirect(url_for("invoice_detail", iid=iid))

    @app.route("/invoices/bulk-remind", methods=["POST"])
    @admin_required
    def invoices_bulk_remind():
        db = Session()
        ids = parse_selected_invoice_ids(request.form)
        if not ids:
            flash(t("bulk_remind_none"), "warning")
            return redirect(invoices_return_url())
        rows = (
            db.query(Invoice)
            .filter(Invoice.id.in_(ids), Invoice.status.in_(("draft", "issued", "acknowledged")))
            .order_by(Invoice.year.asc(), Invoice.half.asc(), Invoice.seq.asc())
            .all()
        )
        if not rows:
            flash(t("bulk_remind_none"), "warning")
            return redirect(invoices_return_url())
        if request.form.get("compose_ready") != "1":
            for row in rows:
                if row.status == "draft":
                    apply_training_headcounts(db, row)
            db.commit()
            extra = period_hidden_fields()
            qargs = {**request.args.to_dict(flat=True), **{k: v for k, v in extra.items()}}
            return render_mail_compose(
                "issue",
                rows,
                url_for("invoices_bulk_remind", **qargs),
                invoices_return_url(),
                hidden=extra,
                fill=False,
            )
        subject = request.form.get("mail_subject")
        body_text = request.form.get("mail_body")
        sent = failed = skipped = 0
        via = "outbox"
        for row in rows:
            to_list, cc_list = parse_compose_recipients(request.form, row, "issue")
            if not to_list:
                skipped += 1
                continue
            try:
                was_draft = row.status == "draft"
                path = mark_invoice_issued(db, row, show_bank=parse_show_bank())
                mail = send_invoice_email(
                    row,
                    path,
                    kind="issue",
                    subject=subject,
                    body_text=body_text,
                    to_recipients=to_list,
                    cc_recipients=cc_list,
                )
                if mail.get("ok"):
                    sent += 1
                    if mail.get("via") == "smtp":
                        via = "smtp"
                    if was_draft:
                        log_action(db, "invoice", row.invoice_no, "ISSUE", current_user().username)
                else:
                    failed += 1
                log_invoice_mail(db, row, "issue", mail)
            except Exception:
                failed += 1
        db.commit()
        if sent:
            flash(f"{t('bulk_remind_ok')} {sent}{t('rows')}", "success")
            if via == "outbox":
                flash(t("email_saved_outbox"), "info")
        if skipped:
            flash(f"{t('no_email')} {skipped}{t('rows')}", "warning")
        if failed:
            flash(f"{t('hq_bulk_fail')} {failed}{t('rows')}", "warning")
        if not sent and not failed and not skipped:
            flash(t("bulk_remind_none"), "warning")
        return redirect(invoices_return_url())

    @app.route("/invoices/bulk-issue", methods=["POST"])
    @admin_required
    def invoices_bulk_issue():
        db = Session()
        ids = parse_selected_invoice_ids(request.form)
        if not ids:
            flash(t("bulk_issue_none"), "warning")
            return redirect(invoices_return_url())
        rows = (
            db.query(Invoice)
            .filter(Invoice.id.in_(ids), Invoice.status == "draft")
            .order_by(Invoice.year.asc(), Invoice.half.asc(), Invoice.seq.asc())
            .all()
        )
        if not rows:
            flash(t("bulk_issue_none"), "warning")
            return redirect(invoices_return_url())
        issued = 0
        for row in rows:
            mark_invoice_issued(db, row)
            log_action(db, "invoice", row.invoice_no, "ISSUE", current_user().username)
            issued += 1
        db.commit()
        flash(f"{t('bulk_issue_ok')} {issued}{t('rows')}", "success")
        return redirect(invoices_return_url())

    @app.route("/invoices/bulk-delete", methods=["POST"])
    @admin_required
    def invoices_bulk_delete():
        db = Session()
        ids = parse_selected_invoice_ids(request.form)
        if not ids:
            flash(t("bulk_delete_none"), "warning")
            return redirect(invoices_return_url())
        rows = (
            db.query(Invoice)
            .filter(Invoice.id.in_(ids))
            .order_by(Invoice.year.asc(), Invoice.half.asc(), Invoice.seq.asc())
            .all()
        )
        if not rows:
            flash(t("bulk_delete_none"), "warning")
            return redirect(invoices_return_url())
        deleted = 0
        paths = []
        for row in rows:
            paths.extend(delete_invoice_row(db, row))
            deleted += 1
        db.commit()
        unlink_paths(paths)
        flash(f"{t('bulk_delete_ok')} {deleted}{t('rows')}", "success")
        return redirect(invoices_return_url())

    @app.route("/invoices/hq-copy", methods=["GET", "POST"])
    @admin_required
    def invoices_hq_copy():
        db = Session()
        back = invoices_return_url()
        extra = period_hidden_fields()
        qargs = {**request.args.to_dict(flat=True), **{k: v for k, v in extra.items()}}
        if request.method == "GET":
            flash(t("hq_bulk_need_period"), "warning")
            return redirect(back)
        if not hq_copy_emails():
            flash(t("hq_bulk_none"), "danger")
            return redirect(back)
        ids = parse_selected_invoice_ids(request.form)
        year, half = request_year_half()
        nxt = (request.form.get("next") or request.args.get("next") or "").strip()
        if request.form.get("compose_ready") == "1" and ids:
            q = db.query(Invoice).filter(Invoice.id.in_(ids), Invoice.status != "draft")
            if year and half in (1, 2):
                q = q.filter(Invoice.year == year, Invoice.half == half)
            rows = q.order_by(Invoice.year.asc(), Invoice.half.asc(), Invoice.seq.asc()).all()
            periods = {(row.year, row.half) for row in rows}
            if nxt != "collections" and len(periods) > 1:
                flash(t("hq_bulk_need_period"), "warning")
                return redirect(back)
        else:
            if nxt != "collections" and not (year and half in (1, 2)):
                flash(t("hq_bulk_need_period"), "warning")
                return redirect(back)
            status = (request.args.get("status") or request.form.get("status") or "").strip()
            q = filtered_invoices(
                db,
                current_user(),
                year=year,
                half=half,
                status=False if status in {"", "draft"} else status,
            )
            rows = (
                q.filter(Invoice.status != "draft")
                .order_by(Invoice.year.asc(), Invoice.half.asc(), Invoice.seq.asc())
                .all()
            )
        if not rows:
            flash(t("hq_bulk_none"), "warning")
            return redirect(back)
        if request.form.get("compose_ready") != "1":
            return render_mail_compose(
                "hq",
                rows,
                url_for("invoices_hq_copy", **qargs),
                back,
                hidden=extra,
                fill=False,
            )
        subject = request.form.get("mail_subject")
        body_text = request.form.get("mail_body")
        show_bank = parse_show_bank()
        attach_pdf, attach_ppt = parse_attach_formats()
        smtp_retry_errors = {
            "smtp_timeout",
            "smtp_connect_failed",
            "smtp_too_large",
            "smtp_send_failed",
            "smtp_port_blocked",
        }
        try:
            paths = []
            for row in rows:
                try:
                    paths.append(rebuild_pdf(row, show_bank=show_bank))
                except Exception:
                    log_action(db, "invoice", row.invoice_no, "HQ_COPY", "pdf_rebuild_failed")
            merged_pdf = merge_pdf_files(paths)
            if not merged_pdf:
                flash(t("hq_bulk_fail"), "danger")
                db.commit()
                return redirect(back)
            stamp = date.today().strftime("%Y%m%d")
            extra_files = []
            mail_limit = 6 * 1024 * 1024
            if attach_ppt and (len(paths) > 10 or len(merged_pdf) > 2_500_000):
                flash(t("hq_bulk_ppt_mail_skip"), "info")
                attach_ppt = False
                attach_pdf = True
            if attach_ppt:
                try:
                    ppt_path = PDF_DIR / f"PGU_invoices_{stamp}.pptx"
                    pdf_bytes_to_pptx(merged_pdf, ppt_path)
                    ppt_bytes = ppt_path.read_bytes()
                    if len(merged_pdf) + len(ppt_bytes) > mail_limit:
                        raise ValueError("ppt too large")
                    extra_files.append((ppt_bytes, f"PGU_invoices_{stamp}.pptx"))
                except Exception:
                    log_action(db, "invoice", "HQ_COPY", "HQ_COPY", "ppt_build_failed")
                    flash(t("hq_bulk_ppt_mail_skip"), "warning")
                    attach_pdf = True
            pdf_bytes = merged_pdf if attach_pdf or not extra_files else None
            if not pdf_bytes and not extra_files:
                pdf_bytes = merged_pdf
            if (len(pdf_bytes or b"") + sum(len(item[0] or b"") for item in extra_files)) > mail_limit:
                extra_files = []
                pdf_bytes = merged_pdf
                flash(t("hq_bulk_ppt_mail_skip"), "info")
            pdf_name = f"PGU_invoices_{stamp}.pdf"
            mail = send_combined_pdf_email(
                invoices=rows,
                pdf_bytes=pdf_bytes,
                pdf_name=pdf_name,
                subject=subject,
                body_text=body_text,
                to_recipients=hq_copy_emails(),
                kind="hq",
                extra_attachments=extra_files or None,
            )
            if (
                not mail.get("ok")
                and extra_files
                and mail.get("error") in smtp_retry_errors
            ):
                flash(t("hq_bulk_ppt_mail_skip"), "warning")
                extra_files = []
                pdf_bytes = merged_pdf
                mail = send_combined_pdf_email(
                    invoices=rows,
                    pdf_bytes=pdf_bytes,
                    pdf_name=pdf_name,
                    subject=subject,
                    body_text=body_text,
                    to_recipients=hq_copy_emails(),
                    kind="hq",
                    extra_attachments=None,
                )
        except Exception:
            logging.getLogger("pgu.mail").exception("HQ bulk send failed")
            flash(t("hq_bulk_fail"), "danger")
            db.commit()
            return redirect(back)
        flash_mail_result(mail, "hq_bulk_ok", commit=False)
        if mail.get("ok") and attach_ppt and extra_files:
            flash(t("hq_bulk_ppt_ok"), "info")
        log_action(
            db,
            "invoice",
            "HQ_COPY",
            "HQ_COPY" if mail.get("ok") else "HQ_COPY_FAIL",
            f"combined={len(rows)};pdf={int(bool(pdf_bytes))};ppt={int(bool(extra_files))};{mail_audit_detail(mail)}",
        )
        db.commit()
        return redirect(back)

    def send_invoice_download(path, download_name):
        resp = send_file(path, as_attachment=True, download_name=download_name)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        return resp

    def send_invoice_bytes(data, download_name, mimetype):
        buf = BytesIO(data)
        buf.seek(0)
        resp = send_file(
            buf,
            as_attachment=True,
            download_name=download_name,
            mimetype=mimetype,
        )
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        return resp

    @app.route("/invoices/<int:year>/h<int:half>/bundle")
    @admin_required
    def invoices_period_bundle(year, half):
        year, half = parse_period_pair(year, half)
        fmt = (request.args.get("fmt") or "pdf").strip().lower()
        if fmt in {"pptx", "ppt"}:
            fmt = "ppt"
        if fmt not in {"pdf", "ppt"}:
            abort(404)
        db = Session()
        rows = (
            filtered_invoices(db, current_user(), year=year, half=half)
            .order_by(Invoice.year.asc(), Invoice.half.asc(), Invoice.seq.asc())
            .all()
        )
        back_args = request.args.to_dict(flat=True)
        back_args.pop("fmt", None)
        back_args.pop("bank", None)
        back_args.pop("year", None)
        back_args.pop("half", None)
        back = url_for("invoices_period", year=year, half=half, **back_args)
        if not rows:
            flash(t("bulk_download_none"), "warning")
            return redirect(back)
        show_bank = parse_show_bank()
        paths = []
        for row in rows:
            try:
                paths.append(rebuild_pdf(row, show_bank=show_bank))
            except Exception:
                log_action(db, "invoice", row.invoice_no, "DOWNLOAD_BUNDLE", "pdf_rebuild_failed")
        merged_pdf = merge_pdf_files(paths)
        if not merged_pdf:
            flash(t("bulk_download_fail"), "danger")
            db.commit()
            return redirect(back)
        stamp = f"{year}H{half}"
        if fmt == "ppt":
            try:
                ppt_path = PDF_DIR / f"PGU_invoices_{stamp}.pptx"
                pdf_bytes_to_pptx(merged_pdf, ppt_path)
            except Exception:
                logging.getLogger("pgu.mail").exception("Period PPT bundle failed")
                flash(t("bulk_download_fail"), "danger")
                db.commit()
                return redirect(back)
            log_action(
                db,
                "invoice",
                f"{year}-H{half}",
                "DOWNLOAD_BUNDLE",
                f"fmt=ppt;combined={len(rows)};bank={int(bool(show_bank))}",
            )
            db.commit()
            return send_invoice_download(ppt_path, f"PGU_invoices_{stamp}.pptx")
        log_action(
            db,
            "invoice",
            f"{year}-H{half}",
            "DOWNLOAD_BUNDLE",
            f"fmt=pdf;combined={len(rows)};bank={int(bool(show_bank))}",
        )
        db.commit()
        return send_invoice_bytes(merged_pdf, f"PGU_invoices_{stamp}.pdf", "application/pdf")

    @app.route("/invoices/<int:iid>/pdf")
    @login_required
    def invoice_pdf(iid):
        db = Session()
        user = current_user()
        row = db.get(Invoice, iid)
        if not row:
            return redirect(url_for("invoices"))
        if user.role != "admin" and row.subsidiary_id != user.subsidiary_id:
            flash(t("no_permission"), "danger")
            return redirect(url_for("invoices"))
        show_bank = parse_show_bank()
        if user.role == "admin" and not show_bank:
            path = PDF_DIR / f"{row.invoice_no}-nobank.pdf"
            generate_invoice_pdf(row, path, show_bank=False)
        else:
            path = rebuild_pdf(row, show_bank=show_bank)
            db.commit()
        return send_invoice_download(path, f"{row.invoice_no}.pdf")

    @app.route("/invoices/<int:iid>/ppt")
    @admin_required
    def invoice_ppt(iid):
        db = Session()
        row = db.get(Invoice, iid)
        if not row:
            return redirect(url_for("invoices"))
        show_bank = parse_show_bank()
        suffix = "" if show_bank else "-nobank"
        path = PDF_DIR / f"{row.invoice_no}{suffix}.pptx"
        generate_invoice_ppt(row, path, show_bank=show_bank)
        return send_invoice_download(path, f"{row.invoice_no}.pptx")

    @app.route("/invoices/template")
    @admin_required
    def invoice_template():
        wb = Workbook()
        ws = wb.active
        ws.title = "invoices"
        ws.append(["교육명", "교육일정", "교육담당자명", "법인코드", "학습자 이름", "원화 교육비"])
        ws.append(
            [
                "POSCO Group Leadership Program",
                "2026-03-02 ~ 2026-03-06",
                "Kim Minjun",
                "02VN01",
                "Nguyen Van A",
                1500000,
            ]
        )
        ws.append(
            [
                "POSCO Group Leadership Program",
                "2026-03-02 ~ 2026-03-06",
                "Kim Minjun",
                "02VN01",
                "Tran Thi B",
                1500000,
            ]
        )
        bio = BytesIO()
        wb.save(bio)
        bio.seek(0)
        return send_file(
            bio,
            as_attachment=True,
            download_name="invoice_upload_template.xlsx",
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    @app.route("/invoices/upload", methods=["POST"])
    @admin_required
    def invoice_upload():
        db = Session()
        f = request.files.get("file")
        period_year = request.form.get("year", type=int)
        period_half = request.form.get("half", type=int)
        back = (
            url_for("invoices_period", year=period_year, half=period_half)
            if period_year and period_half in (1, 2)
            else url_for("invoices")
        )
        if not f or not allowed_file(f.filename):
            flash(t("invalid_file"), "danger")
            return redirect(back)
        currency = (request.form.get("currency") or "USD").upper()
        if currency not in ("USD", "EUR"):
            currency = "USD"
        rate = _as_rate(request.form.get("exchange_rate") or 0)
        rate_date = _as_date(request.form.get("rate_date") or date.today())
        if rate <= 0:
            flash(t("required"), "danger")
            return redirect(back)
        try:
            rows = load_table(f)
        except Exception:
            flash(t("upload_fail"), "danger")
            return redirect(back)

        groups = {}
        errors = 0
        for row in rows:
            try:
                code = str(norm_key(row, "법인코드", "subsidiary_code", "code")).strip().upper()
                title = str(norm_key(row, "교육명", "education_name", "title")).strip()
                instructor = str(norm_key(row, "교육담당자명", "instructor")).strip()
                learner = str(norm_key(row, "학습자 이름", "learner_name", "learner")).strip()
                unit = _as_money(norm_key(row, "원화 교육비", "unit_price_krw", "amount_krw"))
                period_raw = norm_key(row, "교육일정", "period")
                start = _as_date(norm_key(row, "period_start", "start_date")) if norm_key(row, "period_start", "start_date") else None
                end = _as_date(norm_key(row, "period_end", "end_date")) if norm_key(row, "period_end", "end_date") else None
                ps, pe = parse_period(period_raw, start, end)
                if not code or not title or unit <= 0:
                    errors += 1
                    continue
                key = (code, title, ps.isoformat(), pe.isoformat())
                groups.setdefault(
                    key,
                    {"instructor": instructor, "items": []},
                )
                if instructor:
                    groups[key]["instructor"] = instructor
                groups[key]["items"].append({"learner": learner, "unit": unit})
            except Exception:
                errors += 1

        created = 0
        for (code, title, ps, pe), payload in groups.items():
            sub = db.query(Subsidiary).filter_by(code=code).first()
            if not sub:
                errors += 1
                continue
            period_start = _as_date(ps)
            period_end = _as_date(pe)
            year = period_start.year
            half = half_from_date(period_start)
            if period_year and period_half in (1, 2) and (year != period_year or half != period_half):
                errors += 1
                continue
            inv_no, seq = next_invoice_no(db, year, half)
            inv = Invoice(
                invoice_no=inv_no,
                year=year,
                half=half,
                seq=seq,
                subsidiary_id=sub.id,
                education_name=title,
                period_start=period_start,
                period_end=period_end,
                instructor=payload["instructor"],
                qty=0,
                unit_price_krw=0,
                amount_krw=0,
                currency=currency,
                exchange_rate=rate,
                rate_date=rate_date,
                amount_fx=0,
                vat_rate=0,
                status="draft",
                document_date=date.today(),
            )
            for item in payload["items"]:
                unit = item["unit"]
                inv.items.append(
                    InvoiceItem(
                        learner_name=item["learner"],
                        description=title,
                        qty=1,
                        unit_price_krw=unit,
                        amount_krw=unit,
                    )
                )
            apply_invoice_totals(inv)
            db.add(inv)
            db.flush()
            log_action(db, "invoice", inv.invoice_no, "BULK_CREATE", f"{code} {title}")
            created += 1
        db.commit()
        flash(f"{t('upload_ok')} · {t('created_n')} {created} / {t('errors')} {errors}", "success")
        return redirect(back)

    @app.route("/collections")
    @admin_required
    def collections():
        return redirect(url_for("invoices"))

    @app.route("/logs")
    @admin_required
    def logs():
        db = Session()
        rows = db.query(AuditLog).order_by(AuditLog.created_at.desc()).limit(300).all()
        return render_template("logs.html", rows=rows)

    def backup_cell(value):
        if value is None:
            return ""
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(value, date):
            return value.strftime("%Y-%m-%d")
        if isinstance(value, Decimal):
            return f"{value:.2f}"
        if isinstance(value, bool):
            return "Y" if value else "N"
        return value

    def backup_json_value(value):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        if isinstance(value, date):
            return value.strftime("%Y-%m-%d")
        if isinstance(value, Decimal):
            return f"{value:.2f}"
        return value

    def append_sheet(wb, title, headers, rows):
        ws = wb.create_sheet(title)
        ws.append(headers)
        for row in rows:
            ws.append([backup_cell(v) for v in row])
        if "Sheet" in wb.sheetnames and len(wb.sheetnames) > 1:
            del wb["Sheet"]

    def model_columns(model, exclude=()):
        skip = set(exclude)
        return [prop.key for prop in class_mapper(model).column_attrs if prop.key not in skip]

    def dump_model(wb, db, title, model, exclude=(), extra_headers=(), extra_fn=None):
        cols = model_columns(model, exclude=exclude)
        headers = list(cols) + list(extra_headers)
        rows = []
        for row in db.query(model).order_by(model.id).all():
            values = [getattr(row, col) for col in cols]
            extra = extra_fn(row) if extra_fn else ()
            rows.append(tuple(values) + tuple(extra))
        append_sheet(wb, title, headers, rows)

    def build_data_workbook(db):
        wb = Workbook()
        dump_model(wb, db, "subsidiaries", Subsidiary, exclude=("emails", "hr_emails"))
        dump_model(wb, db, "trainings", Training)
        dump_model(
            wb,
            db,
            "invoices",
            Invoice,
            extra_headers=("subsidiary_code", "subsidiary_name_ko", "subsidiary_name_en"),
            extra_fn=lambda r: (
                getattr(r.subsidiary, "code", "") or "",
                getattr(r.subsidiary, "name_ko", "") or "",
                getattr(r.subsidiary, "name_en", "") or "",
            ),
        )
        dump_model(
            wb,
            db,
            "invoice_items",
            InvoiceItem,
            extra_headers=("invoice_no",),
            extra_fn=lambda r: ((r.invoice.invoice_no if r.invoice else "") or "",),
        )
        roster_rows = []
        for inv in db.query(Invoice).order_by(Invoice.id).all():
            for person in invoice_roster(inv):
                roster_rows.append(
                    (
                        inv.invoice_no,
                        inv.year,
                        inv.half,
                        person.get("program") or "",
                        person.get("entity") or "",
                        person.get("entity_code") or "",
                        person.get("name") or "",
                    )
                )
        append_sheet(
            wb,
            "invoice_roster",
            ["invoice_no", "year", "half", "program", "entity", "entity_code", "learner_name"],
            roster_rows,
        )
        dump_model(wb, db, "users", User, exclude=("password_hash",))
        dump_model(wb, db, "audit_logs", AuditLog)
        hq = load_hq_settings()
        append_sheet(wb, "hq_settings", ["key", "value"], [(k, hq.get(k, "")) for k in hq.keys()])
        append_sheet(
            wb,
            "periods",
            ["year", "half"],
            [(y, h) for y, h in sorted(load_declared_periods())],
        )
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        return buf

    def build_tables_json(db):
        payload = {
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "omitted": ["subsidiary.emails", "subsidiary.hr_emails", "users.password_hash"],
            "tables": {},
        }
        specs = (
            ("subsidiaries", Subsidiary, ("emails", "hr_emails")),
            ("trainings", Training, ()),
            ("invoices", Invoice, ()),
            ("invoice_items", InvoiceItem, ()),
            ("users", User, ("password_hash",)),
            ("audit_logs", AuditLog, ()),
        )
        for name, model, exclude in specs:
            cols = model_columns(model, exclude=exclude)
            rows = []
            for row in db.query(model).order_by(model.id).all():
                rows.append({col: backup_json_value(getattr(row, col)) for col in cols})
            payload["tables"][name] = rows
        payload["hq_settings"] = load_hq_settings()
        payload["periods"] = [{"year": y, "half": h} for y, h in sorted(load_declared_periods())]
        return json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

    def add_instance_files(zf):
        pdf_n = ppt_n = 0
        for name in ("hq_settings.json", "periods.json"):
            path = INSTANCE_DIR / name
            if path.exists():
                zf.write(path, name)
        if STAMP_PATH.exists():
            zf.write(STAMP_PATH, f"hq/{STAMP_PATH.name}")
        if MASTER_JSON.exists():
            zf.write(MASTER_JSON, MASTER_JSON.name)
        if PDF_DIR.exists():
            for path in sorted(PDF_DIR.iterdir()):
                if path.name.startswith("_") or not path.is_file():
                    continue
                if path.suffix.lower() == ".pdf":
                    zf.write(path, f"invoices_pdf/{path.name}")
                    pdf_n += 1
                elif path.suffix.lower() == ".pptx":
                    zf.write(path, f"invoices_ppt/{path.name}")
                    ppt_n += 1
        return pdf_n, ppt_n

    def backup_file_counts():
        pdf_n = 0
        ppt_n = 0
        if PDF_DIR.exists():
            pdf_n = sum(1 for p in PDF_DIR.glob("*.pdf") if not p.name.startswith("_"))
            ppt_n = sum(1 for p in PDF_DIR.glob("*.pptx") if not p.name.startswith("_"))
        return pdf_n, ppt_n

    def no_store(resp):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
        return resp

    @app.route("/backup")
    @admin_required
    def backup():
        db = Session()
        pdf_n, ppt_n = backup_file_counts()
        return render_template(
            "backup.html",
            counts={
                "subsidiaries": db.query(Subsidiary).count(),
                "trainings": db.query(Training).count(),
                "invoices": db.query(Invoice).count(),
                "items": db.query(InvoiceItem).count(),
                "users": db.query(User).count(),
                "logs": db.query(AuditLog).count(),
                "pdfs": pdf_n,
                "ppts": ppt_n,
            },
            has_settings=(INSTANCE_DIR / "hq_settings.json").exists(),
            has_stamp=STAMP_PATH.exists(),
            has_master=MASTER_JSON.exists(),
        )

    @app.route("/backup/full")
    @admin_required
    def backup_full():
        db = Session()
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        zip_buf = BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(f"PGU_data_{stamp}.xlsx", build_data_workbook(db).getvalue())
            zf.writestr("data.json", build_tables_json(db))
            pdf_n, ppt_n = add_instance_files(zf)
            zf.writestr(
                "MANIFEST.txt",
                "\n".join(
                    [
                        f"exported_at={stamp}",
                        f"subsidiaries={db.query(Subsidiary).count()}",
                        f"trainings={db.query(Training).count()}",
                        f"invoices={db.query(Invoice).count()}",
                        f"invoice_items={db.query(InvoiceItem).count()}",
                        f"users={db.query(User).count()}",
                        f"logs={db.query(AuditLog).count()}",
                        f"pdf={pdf_n}",
                        f"ppt={ppt_n}",
                        "omitted=subsidiary emails, user password hashes",
                    ]
                )
                + "\n",
            )
        zip_buf.seek(0)
        log_action(
            db,
            "backup",
            stamp,
            "BACKUP_FULL",
            f"invoices={db.query(Invoice).count()} pdf={pdf_n} ppt={ppt_n}",
        )
        db.commit()
        return no_store(
            send_file(
                zip_buf,
                as_attachment=True,
                download_name=f"PGU_backup_{stamp}.zip",
                mimetype="application/zip",
            )
        )

    @app.route("/backup/download")
    @admin_required
    def backup_download():
        db = Session()
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        xlsx_buf = build_data_workbook(db)
        log_action(
            db,
            "backup",
            stamp,
            "BACKUP_EXCEL",
            f"invoices={db.query(Invoice).count()}",
        )
        db.commit()
        return no_store(
            send_file(
                xlsx_buf,
                as_attachment=True,
                download_name=f"PGU_data_{stamp}.xlsx",
                mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        )

    @app.route("/backup/files")
    @admin_required
    def backup_files():
        db = Session()
        stamp = datetime.now().strftime("%Y%m%d_%H%M")
        zip_buf = BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            pdf_n, ppt_n = add_instance_files(zf)
        zip_buf.seek(0)
        log_action(
            db,
            "backup",
            stamp,
            "BACKUP_FILES",
            f"pdf={pdf_n} ppt={ppt_n}",
        )
        db.commit()
        return no_store(
            send_file(
                zip_buf,
                as_attachment=True,
                download_name=f"PGU_files_{stamp}.zip",
                mimetype="application/zip",
            )
        )

    return app


app = create_app()

if __name__ == "__main__":
    import socket
    import sys

    host = "0.0.0.0"
    port = 5000
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        in_use = probe.connect_ex(("127.0.0.1", port)) == 0
    if in_use:
        print(
            f"Port {port} is already in use. Stop the other python app.py process and retry.\n"
            f"포트 {port}가 이미 사용 중입니다. 다른 Flask 창을 종료한 뒤 다시 실행하세요.",
            file=sys.stderr,
        )
        raise SystemExit(1)
    print(f"Database: {Config.SQLALCHEMY_DATABASE_URI.split('://', 1)[0]}")
    app.run(host=host, port=port, debug=True, use_reloader=False)
