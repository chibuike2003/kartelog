import os
import re
import io
import csv
import uuid
import json
import hmac
import hashlib
import random
import threading
import requests
from datetime import datetime, timedelta
from dotenv import load_dotenv

from flask import (
    Flask, render_template, request, redirect, url_for,
    flash, jsonify, abort, Response
)
from flask_sqlalchemy import SQLAlchemy
from flask_login import (
    LoginManager, UserMixin, login_user, logout_user,
    login_required, current_user
)
from flask_socketio import SocketIO, emit, join_room
from flask_mail import Mail, Message
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename

load_dotenv()

app = Flask(__name__)
app.config['SECRET_KEY'] = os.getenv('SECRET_KEY', 'kartelog-enterprise-secret-2026')
app.config['SQLALCHEMY_DATABASE_URI'] = os.getenv('DATABASE_URL', 'sqlite:///kartelog.db')
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024
app.config['UPLOAD_FOLDER'] = os.path.join('static', 'uploads')
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

app.config['MAIL_SERVER'] = os.getenv('MAIL_SERVER', 'smtp.gmail.com')
app.config['MAIL_PORT'] = int(os.getenv('MAIL_PORT', 587))
app.config['MAIL_USE_TLS'] = os.getenv('MAIL_USE_TLS', 'True').lower() == 'true'
app.config['MAIL_USERNAME'] = os.getenv('MAIL_USERNAME')
app.config['MAIL_PASSWORD'] = os.getenv('MAIL_PASSWORD')

PAYSTACK_SECRET_KEY = os.getenv('PAYSTACK_SECRET_KEY', '')
PAYSTACK_PUBLIC_KEY = os.getenv('PAYSTACK_PUBLIC_KEY', '')
GOOGLE_MAPS_API_KEY = os.getenv('GOOGLE_MAPS_API_KEY', '')
GOOGLE_MEET_BASE_URL = os.getenv('GOOGLE_MEET_BASE_URL', 'https://meet.google.com/new')
PLATFORM_COMMISSION_RATE = 0.05  # Automatic 5% Kartelog commission on goods/services & dispatch

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'webp', 'pdf'}

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'auth'
socketio = SocketIO(app, cors_allowed_origins="*", async_mode='threading')
mail = Mail(app)


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


# ==============================================================================
# ENTERPRISE DATABASE MODELS
# ==============================================================================

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    full_name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    phone = db.Column(db.String(20), nullable=False)
    password_hash = db.Column(db.String(256), nullable=False)
    role = db.Column(db.String(20), default='customer', index=True)  # customer, vendor, rider, admin

    # Business & KYC Verification
    business_name = db.Column(db.String(150))
    business_category = db.Column(db.String(80))
    business_address = db.Column(db.String(255))
    business_lat = db.Column(db.Float, default=6.4698)   # Lekki / Nigeria default coords
    business_lng = db.Column(db.Float, default=3.5852)
    kyc_id_doc = db.Column(db.String(255))
    kyc_cac_doc = db.Column(db.String(255))
    is_verified = db.Column(db.Boolean, default=False)
    verification_status = db.Column(db.String(30), default='unsubmitted')

    # Live Rider GPS, Shift & Delivery Zone
    current_lat = db.Column(db.Float, default=6.4698)
    current_lng = db.Column(db.Float, default=3.5852)
    is_online = db.Column(db.Boolean, default=True)
    service_zone = db.Column(db.String(120), default='Lekki / Lagos')
    saved_delivery_address = db.Column(db.String(255), default='')
    secondary_delivery_address = db.Column(db.String(255), default='')

    # Paystack NUBAN Payout Configuration
    bank_code = db.Column(db.String(20))
    bank_name = db.Column(db.String(100))
    account_number = db.Column(db.String(20))
    account_name = db.Column(db.String(120))
    paystack_recipient_code = db.Column(db.String(100))

    # Reputation, Fraud Counters & Account Guardrails
    rating_avg = db.Column(db.Float, default=5.0)
    rating_count = db.Column(db.Integer, default=0)
    poaching_flags = db.Column(db.Integer, default=0)
    is_suspended = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class Listing(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    vendor_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    title = db.Column(db.String(150), nullable=False)
    listing_type = db.Column(db.String(20), nullable=False)  # 'product' or 'service'
    category = db.Column(db.String(80), nullable=False)
    description = db.Column(db.Text, nullable=False)
    base_price = db.Column(db.Float, nullable=False)
    min_bargain_price = db.Column(db.Float, nullable=True)
    stock_qty = db.Column(db.Integer, default=25)
    is_featured = db.Column(db.Boolean, default=False)
    image_url = db.Column(db.String(255), default='https://images.unsplash.com/photo-1523275335684-37898b6baf30?w=600')
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    vendor = db.relationship('User', backref='listings')


class CartItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    customer_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    listing_id = db.Column(db.Integer, db.ForeignKey('listing.id'), nullable=False)
    quantity = db.Column(db.Integer, default=1)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    customer = db.relationship('User', backref='cart_items')
    listing = db.relationship('Listing')


class OrderNegotiation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    order_ref = db.Column(db.String(30), unique=True, index=True, default=lambda: f"KTL-{uuid.uuid4().hex[:8].upper()}")
    order_mode = db.Column(db.String(20), nullable=False)  # 'marketplace', 'bundle', or 'standalone_dispatch'

    customer_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    vendor_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    rider_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=True)
    listing_id = db.Column(db.Integer, db.ForeignKey('listing.id'), nullable=True)

    item_summary = db.Column(db.String(255), nullable=False)
    bundle_items_json = db.Column(db.Text, default='[]')
    quantity_requested = db.Column(db.Integer, default=1)
    pickup_address = db.Column(db.String(255), nullable=False)
    delivery_address = db.Column(db.String(255), nullable=False)
    delivery_lat = db.Column(db.Float, default=6.4750)
    delivery_lng = db.Column(db.Float, default=3.5920)
    scheduled_slot = db.Column(db.String(100), nullable=True)

    # Google Meet Call Link per Order
    meet_room_url = db.Column(db.String(255), default=GOOGLE_MEET_BASE_URL)

    # Multi-round goods/service price negotiation + Expiry Window
    original_item_price = db.Column(db.Float, default=0.0)
    customer_item_offer = db.Column(db.Float, default=0.0)
    vendor_item_counter = db.Column(db.Float, default=0.0)
    agreed_item_price = db.Column(db.Float, default=0.0)
    item_bargain_rounds = db.Column(db.Integer, default=0)
    item_price_status = db.Column(db.String(20), default='negotiating')
    offer_expires_at = db.Column(db.DateTime, default=lambda: datetime.utcnow() + timedelta(hours=24))

    # Multi-round dispatch rider price negotiation & exclusive lock
    requires_dispatch = db.Column(db.Boolean, default=True)
    customer_rider_offer = db.Column(db.Float, default=0.0)
    rider_counter_offer = db.Column(db.Float, default=0.0)
    agreed_rider_price = db.Column(db.Float, default=0.0)
    rider_bargain_rounds = db.Column(db.Integer, default=0)
    rider_price_status = db.Column(db.String(20), default='open')
    dispatch_locked = db.Column(db.Boolean, default=False)

    # Negotiation History & In-Order Text Thread
    negotiation_log = db.Column(db.Text, default='[]')
    order_messages_json = db.Column(db.Text, default='[]')

    # Proof of Pickup / Delivery Evidence & Mandatory OTP
    pickup_proof_img = db.Column(db.String(255), nullable=True)
    delivery_proof_img = db.Column(db.String(255), nullable=True)

    # Escrow & 5% Automatic Commission Accounting
    total_paid = db.Column(db.Float, default=0.0)
    kartelog_item_fee = db.Column(db.Float, default=0.0)
    vendor_net_payout = db.Column(db.Float, default=0.0)
    kartelog_rider_fee = db.Column(db.Float, default=0.0)
    rider_net_payout = db.Column(db.Float, default=0.0)

    paystack_ref = db.Column(db.String(100))
    payment_status = db.Column(db.String(30), default='unpaid')
    delivery_otp = db.Column(db.String(6), default=lambda: str(random.randint(100000, 999999)))
    order_status = db.Column(db.String(30), default='negotiating')

    # Post-delivery Verified Review & Rating
    review_rating = db.Column(db.Integer, nullable=True)
    review_comment = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    customer = db.relationship('User', foreign_keys=[customer_id])
    vendor = db.relationship('User', foreign_keys=[vendor_id])
    rider = db.relationship('User', foreign_keys=[rider_id])
    listing = db.relationship('Listing', foreign_keys=[listing_id])


class Advertisement(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    advertiser_name = db.Column(db.String(120), nullable=False)
    advertiser_email = db.Column(db.String(120), nullable=False)
    headline = db.Column(db.String(140), nullable=False)
    target_url = db.Column(db.String(255), nullable=False)
    banner_image = db.Column(db.String(255), nullable=False)
    plan_type = db.Column(db.String(30), nullable=False)
    amount_paid = db.Column(db.Float, nullable=False)
    paystack_ref = db.Column(db.String(100), unique=True)
    is_paid = db.Column(db.Boolean, default=False)
    is_approved = db.Column(db.Boolean, default=True)
    expires_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class SupportTicket(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    ticket_ref = db.Column(db.String(25), unique=True, default=lambda: f"SUP-{uuid.uuid4().hex[:6].upper()}")
    ticket_type = db.Column(db.String(30), nullable=False)
    order_ref = db.Column(db.String(30), nullable=True)
    sender_name = db.Column(db.String(120), nullable=False)
    sender_email = db.Column(db.String(120), nullable=False)
    subject = db.Column(db.String(200), nullable=False)
    message = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(30), default='open')
    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class EventAuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    event_category = db.Column(db.String(40), nullable=False, index=True)
    severity = db.Column(db.String(20), default='info')
    actor_name = db.Column(db.String(120), default='Guest/System')
    actor_role = db.Column(db.String(30), default='system')
    ip_address = db.Column(db.String(60), default='0.0.0.0')
    description = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, index=True)


@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))


# ==============================================================================
# SECURITY, EMAIL, GOOGLE MEET & PAYSTACK HELPERS
# ==============================================================================

def record_platform_event(category, description, severity='info', user=None):
    actor = user or (current_user if current_user.is_authenticated else None)
    actor_name = f"{actor.full_name} ({actor.email})" if actor else "Visitor / Automated System"
    actor_role = actor.role if actor else "guest"
    ip_addr = request.headers.get('X-Forwarded-For', request.remote_addr) if request else '127.0.0.1'

    entry = EventAuditLog(
        event_category=category,
        severity=severity,
        actor_name=actor_name,
        actor_role=actor_role,
        ip_address=ip_addr,
        description=description
    )
    db.session.add(entry)
    db.session.commit()

    payload = {
        "id": entry.id,
        "category": entry.event_category,
        "severity": entry.severity,
        "actor": entry.actor_name,
        "role": entry.actor_role,
        "ip": entry.ip_address,
        "description": entry.description,
        "timestamp": entry.created_at.strftime("%Y-%m-%d %H:%M:%S UTC")
    }
    socketio.emit('superadmin_new_event', payload, room='superadmin_monitor')


def sanitize_anti_poaching(text):
    phone_matches = re.findall(r'(\+?\d[\d\s\-]{7,}\d)', text)
    email_matches = re.findall(r'[\w\.-]+@[\w\.-]+\.\w+', text)
    if (phone_matches or email_matches) and current_user.is_authenticated:
        current_user.poaching_flags = (current_user.poaching_flags or 0) + 1
        db.session.commit()
        record_platform_event(
            "FRAUD_GUARD",
            f"Redacted contact info in pre-escrow message (Flag #{current_user.poaching_flags}).",
            severity="warning"
        )
    cleaned = re.sub(r'(\+?\d[\d\s\-]{7,}\d)', '[PHONE HIDDEN UNTIL ESCROW PAYMENT]', text)
    cleaned = re.sub(r'[\w\.-]+@[\w\.-]+\.\w+', '[EMAIL HIDDEN UNTIL PAYMENT]', cleaned)
    return cleaned


def _deliver_mail_worker(to_email, subject, body):
    with app.app_context():
        try:
            if app.config['MAIL_USERNAME'] and app.config['MAIL_PASSWORD'] and to_email:
                msg = Message(subject, sender=app.config['MAIL_USERNAME'], recipients=[to_email])
                msg.body = body
                mail.send(msg)
        except Exception as e:
            print(f"[Email Log] To: {to_email} | Subject: {subject} | Note: {e}")


def send_async_email(to_email, subject, body):
    if not to_email:
        return
    threading.Thread(target=_deliver_mail_worker, args=(to_email, subject, body), daemon=True).start()


def notify_order_parties(order, subject, body_for_customer=None, body_for_vendor=None, body_for_rider=None, notify_admin=False):
    if order.customer and body_for_customer:
        send_async_email(order.customer.email, subject, body_for_customer)
    if order.vendor and body_for_vendor:
        send_async_email(order.vendor.email, subject, body_for_vendor)
    if order.rider and body_for_rider:
        send_async_email(order.rider.email, subject, body_for_rider)
    if notify_admin:
        for adm in User.query.filter_by(role='admin').all():
            send_async_email(adm.email, f"[SuperAdmin Alert] {subject}", body_for_customer or body_for_vendor or body_for_rider or subject)


def paystack_headers():
    return {
        "Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
        "Content-Type": "application/json"
    }


def verify_paystack_transaction_server(reference, expected_ngn):
    if not PAYSTACK_SECRET_KEY or PAYSTACK_SECRET_KEY.startswith('sk_test_your'):
        return True, "Verified in local simulation mode"

    url = f"https://api.paystack.co/transaction/verify/{reference}"
    try:
        resp = requests.get(url, headers=paystack_headers(), timeout=12).json()
        if not resp.get('status'):
            return False, resp.get('message', 'Paystack verification failed')
        tx = resp.get('data', {})
        paid_ngn = float(tx.get('amount', 0)) / 100.0
        if tx.get('status') == 'success' and paid_ngn + 0.01 >= float(expected_ngn):
            return True, "Verified with Paystack"
        return False, f"Amount mismatch or incomplete payment (Paid: NGN {paid_ngn:,.2f}, Expected: NGN {expected_ngn:,.2f})"
    except Exception as exc:
        return False, f"Paystack verification error: {exc}"


def resolve_nuban_account(account_number, bank_code):
    if not PAYSTACK_SECRET_KEY or PAYSTACK_SECRET_KEY.startswith('sk_test_your'):
        return {"status": True, "data": {"account_name": "VERIFIED KARTELOG PARTNER"}}
    url = f"https://api.paystack.co/bank/resolve?account_number={account_number}&bank_code={bank_code}"
    return requests.get(url, headers=paystack_headers(), timeout=10).json()


def create_paystack_recipient(name, account_number, bank_code):
    if not PAYSTACK_SECRET_KEY or PAYSTACK_SECRET_KEY.startswith('sk_test_your'):
        return f"RCP_SIM_{uuid.uuid4().hex[:10]}"
    url = "https://api.paystack.co/transferrecipient"
    payload = {
        "type": "nuban",
        "name": name,
        "account_number": account_number,
        "bank_code": bank_code,
        "currency": "NGN"
    }
    res = requests.post(url, json=payload, headers=paystack_headers(), timeout=10).json()
    return res['data']['recipient_code'] if res.get('status') else None


def initiate_paystack_transfer(amount_ngn, recipient_code, reason):
    if amount_ngn <= 0:
        return {"status": True, "message": "Zero payout amount"}
    if not recipient_code:
        return {"status": False, "message": "Missing recipient bank code"}
    if not PAYSTACK_SECRET_KEY or PAYSTACK_SECRET_KEY.startswith('sk_test_your'):
        return {"status": True, "message": f"Simulated NGN {amount_ngn:,.2f} payout sent to {recipient_code}"}
    url = "https://api.paystack.co/transfer"
    payload = {
        "source": "balance",
        "amount": int(round(amount_ngn * 100)),
        "recipient": recipient_code,
        "reason": reason
    }
    return requests.post(url, json=payload, headers=paystack_headers(), timeout=10).json()


@app.route('/manifest.json')
def pwa_manifest():
    return Response(manifest_json, mimetype="application/manifest+json")


@app.route('/sw.js')
def service_worker():
    return Response(sw_js, mimetype="application/javascript")


@app.before_request
def check_suspended_user():
    if current_user.is_authenticated and getattr(current_user, 'is_suspended', False):
        logout_user()
        flash("Your account has been suspended by SuperAdmin. Contact support.", "danger")
        return redirect(url_for('support'))


@app.context_processor
def inject_global_context():
    active_ads = Advertisement.query.filter(
        Advertisement.is_paid == True,
        Advertisement.is_approved == True,
        Advertisement.expires_at >= datetime.utcnow()
    ).all()
    cart_count = 0
    if current_user.is_authenticated and current_user.role == 'customer':
        cart_count = CartItem.query.filter_by(customer_id=current_user.id).count()
    return dict(
        active_ads=active_ads,
        paystack_public_key=PAYSTACK_PUBLIC_KEY,
        google_maps_api_key=GOOGLE_MAPS_API_KEY,
        google_meet_base_url=GOOGLE_MEET_BASE_URL,
        cart_count=cart_count
    )


# ==============================================================================
# CORE MARKETPLACE, MULTI-ITEM BUNDLE CART, VENDOR STOREFRONT & AUTH ROUTES
# ==============================================================================

@app.route('/')
def index():
    l_type = request.args.get('type', '')
    category = request.args.get('category', '')
    q = request.args.get('q', '')

    query = Listing.query.join(User).filter(
        Listing.is_active == True,
        User.is_verified == True,
        User.is_suspended == False
    )
    if l_type:
        query = query.filter(Listing.listing_type == l_type)
    if category:
        query = query.filter(Listing.category.ilike(f'%{category}%'))
    if q:
        query = query.filter(Listing.title.ilike(f'%{q}%') | Listing.description.ilike(f'%{q}%'))

    listings = query.order_by(Listing.is_featured.desc(), Listing.created_at.desc()).all()
    verified_vendors = User.query.filter_by(role='vendor', is_verified=True, is_suspended=False).all()
    return render_template(
        'index.html',
        listings=listings,
        verified_vendors=verified_vendors,
        selected_vendor=None,
        l_type=l_type,
        category=category,
        q=q
    )


@app.route('/cart/add', methods=['POST'])
@login_required
def add_to_cart():
    listing = Listing.query.get_or_404(int(request.form.get('listing_id')))
    try:
        qty = max(1, int(request.form.get('quantity', 1) or 1))
    except ValueError:
        qty = 1

    if listing.listing_type == 'product' and qty > (listing.stock_qty or 0):
        flash(f"Only {listing.stock_qty} unit(s) available for '{listing.title}'.", "warning")
        return redirect(url_for('index'))

    existing = CartItem.query.filter_by(customer_id=current_user.id, listing_id=listing.id).first()
    if existing:
        existing.quantity = min(listing.stock_qty or 1, existing.quantity + qty) if listing.listing_type == 'product' else (existing.quantity + qty)
    else:
        db.session.add(CartItem(customer_id=current_user.id, listing_id=listing.id, quantity=qty))
    db.session.commit()
    record_platform_event("CART", f"Added '{listing.title}' x{qty} to multi-item bundle cart.")
    flash(f"Added '{listing.title}' (x{qty}) to your Bundle Cart!", "success")
    return redirect(url_for('view_cart'))


@app.route('/cart')
@login_required
def view_cart():
    items = CartItem.query.filter_by(customer_id=current_user.id).all()
    grouped = {}
    for ci in items:
        vid = ci.listing.vendor_id
        grouped.setdefault(vid, {"vendor": ci.listing.vendor, "items": [], "subtotal": 0.0})
        line_total = round(ci.listing.base_price * ci.quantity, 2)
        grouped[vid]["items"].append({"cart_item": ci, "line_total": line_total})
        grouped[vid]["subtotal"] = round(grouped[vid]["subtotal"] + line_total, 2)
    return render_template('cart.html', grouped_bundles=list(grouped.values()))


@app.route('/cart/remove/<int:item_id>', methods=['POST'])
@login_required
def remove_cart_item(item_id):
    ci = CartItem.query.filter_by(id=item_id, customer_id=current_user.id).first_or_404()
    db.session.delete(ci)
    db.session.commit()
    flash("Item removed from bundle cart.", "info")
    return redirect(url_for('view_cart'))


@app.route('/cart/checkout-bundle/<int:vendor_id>', methods=['POST'])
@login_required
def checkout_vendor_bundle(vendor_id):
    items = CartItem.query.join(Listing).filter(
        CartItem.customer_id == current_user.id,
        Listing.vendor_id == vendor_id
    ).all()
    if not items:
        flash("No items found for this vendor bundle.", "warning")
        return redirect(url_for('view_cart'))

    vendor = User.query.get_or_404(vendor_id)
    total_base = 0.0
    bundle_details = []
    summary_parts = []
    total_units = 0

    for ci in items:
        lst = ci.listing
        if lst.listing_type == 'product' and ci.quantity > (lst.stock_qty or 0):
            flash(f"Insufficient stock for '{lst.title}'. Available: {lst.stock_qty}.", "warning")
            return redirect(url_for('view_cart'))
        line_sum = round(lst.base_price * ci.quantity, 2)
        total_base = round(total_base + line_sum, 2)
        total_units += ci.quantity
        summary_parts.append(f"{lst.title} x{ci.quantity}")
        bundle_details.append({
            "listing_id": lst.id,
            "title": lst.title,
            "listing_type": lst.listing_type,
            "qty": ci.quantity,
            "unit_price": lst.base_price,
            "line_total": line_sum
        })

    customer_bundle_offer = float(request.form.get('customer_item_offer', total_base) or total_base)
    requires_dispatch = request.form.get('requires_dispatch') == 'yes'
    customer_rider_offer = float(request.form.get('customer_rider_offer', 0) or 0)
    delivery_address = request.form.get('delivery_address', '').strip()

    item_status = 'agreed' if customer_bundle_offer >= total_base else 'negotiating'
    agreed_item = total_base if item_status == 'agreed' else 0.0

    log_entry = [{
        "sender": current_user.full_name,
        "role": "Customer (Bundle Order)",
        "item_offer": customer_bundle_offer,
        "rider_offer": customer_rider_offer if requires_dispatch else 0,
        "note": f"Bundle order for {len(bundle_details)} line items.",
        "time": datetime.utcnow().strftime("%H:%M")
    }]

    order = OrderNegotiation(
        order_mode='bundle',
        customer_id=current_user.id,
        vendor_id=vendor.id,
        listing_id=items[0].listing_id,
        item_summary="Bundle: " + ", ".join(summary_parts),
        bundle_items_json=json.dumps(bundle_details),
        quantity_requested=total_units,
        pickup_address=vendor.business_address or "Verified Vendor Store",
        delivery_address=delivery_address,
        original_item_price=total_base,
        customer_item_offer=customer_bundle_offer,
        agreed_item_price=agreed_item,
        item_bargain_rounds=1,
        item_price_status=item_status,
        requires_dispatch=requires_dispatch,
        customer_rider_offer=customer_rider_offer if requires_dispatch else 0,
        rider_price_status='open' if requires_dispatch else 'na',
        negotiation_log=json.dumps(log_entry)
    )
    db.session.add(order)
    for ci in items:
        db.session.delete(ci)
    db.session.commit()

    record_platform_event(
        "NEGOTIATION",
        f"Bundle Order {order.order_ref} created with {vendor.business_name or vendor.full_name} (Bundle Offer: NGN {customer_bundle_offer:,.2f})."
    )
    notify_order_parties(
        order,
        f"New Bundle Order {order.order_ref} - Kartelog",
        body_for_customer=f"Hello {current_user.full_name},\nYour bundle order {order.order_ref} ({order.item_summary}) has been submitted with offer NGN {customer_bundle_offer:,.2f}.",
        body_for_vendor=f"Hello {vendor.full_name},\nCustomer {current_user.full_name} placed Bundle Order {order.order_ref} ({order.item_summary}) with offer NGN {customer_bundle_offer:,.2f}. Log in to accept or counter."
    )
    flash(f"Bundle Order {order.order_ref} created! Bargain or fund escrow now.", "success")
    return redirect(url_for('order_detail', order_ref=order.order_ref))


@app.route('/vendor/<int:vendor_id>')
def vendor_storefront(vendor_id):
    vendor = User.query.filter_by(id=vendor_id, role='vendor').first_or_404()
    listings = Listing.query.filter_by(vendor_id=vendor.id, is_active=True).all()
    reviewed_orders = OrderNegotiation.query.filter(
        OrderNegotiation.vendor_id == vendor.id,
        OrderNegotiation.review_rating.isnot(None)
    ).order_by(OrderNegotiation.created_at.desc()).limit(10).all()

    record_platform_event("MARKETPLACE", f"Viewed vendor storefront '{vendor.business_name or vendor.full_name}'.")
    return render_template(
        'vendor_profile.html',
        vendor=vendor,
        listings=listings,
        reviewed_orders=reviewed_orders
    )


@app.route('/auth', methods=['GET', 'POST'])
def auth():
    if request.method == 'POST':
        action = request.form.get('action')
        if action == 'login':
            email = request.form.get('email', '').strip().lower()
            password = request.form.get('password', '')
            user = User.query.filter_by(email=email).first()
            if user and check_password_hash(user.password_hash, password):
                if user.is_suspended:
                    record_platform_event("AUTH", f"Suspended user attempted login: {email}", severity="critical", user=user)
                    flash("This account is suspended. Contact Kartelog Support.", "danger")
                    return redirect(url_for('support'))
                login_user(user)
                record_platform_event("AUTH", f"User logged in as {user.role.upper()}.", severity="info", user=user)
                flash(f"Welcome back to Kartelog, {user.full_name}!", "success")
                return redirect(url_for('superadmin_panel' if user.role == 'admin' else 'dashboard'))
            record_platform_event("AUTH", f"Failed login attempt for email '{email}'.", severity="warning")
            flash("Invalid email or password.", "danger")

        elif action == 'register':
            email = request.form.get('email', '').strip().lower()
            if User.query.filter_by(email=email).first():
                flash("Email is already registered.", "warning")
                return redirect(url_for('auth'))

            role = request.form.get('role', 'customer')
            if role not in ['customer', 'vendor', 'rider']:
                role = 'customer'

            user = User(
                full_name=request.form.get('full_name', '').strip(),
                email=email,
                phone=request.form.get('phone', '').strip(),
                password_hash=generate_password_hash(request.form.get('password', '')),
                role=role,
                business_name=request.form.get('business_name', '').strip(),
                business_address=request.form.get('business_address', '').strip(),
                is_verified=(role == 'customer')
            )
            db.session.add(user)
            db.session.commit()
            login_user(user)
            record_platform_event("AUTH", f"New {role.upper()} account registered: {user.full_name}.", severity="success", user=user)
            send_async_email(
                user.email,
                "Welcome to Kartelog Marketplace",
                f"Hello {user.full_name},\nYour Kartelog {role.upper()} account has been created."
            )
            flash("Account created successfully!", "success")
            return redirect(url_for('dashboard'))

    return render_template('auth.html')


@app.route('/logout')
@login_required
def logout():
    record_platform_event("AUTH", "User logged out of session.", severity="info")
    logout_user()
    return redirect(url_for('index'))


# ==============================================================================
# DASHBOARD, KYC, WALLET LEDGER, SETTINGS & ORDER DETAIL COMMAND VIEW
# ==============================================================================

@app.route('/dashboard')
@login_required
def dashboard():
    if current_user.role == 'admin':
        return redirect(url_for('superadmin_panel'))

    if current_user.role == 'customer':
        orders = OrderNegotiation.query.filter_by(customer_id=current_user.id).order_by(OrderNegotiation.created_at.desc()).all()
    elif current_user.role == 'vendor':
        orders = OrderNegotiation.query.filter_by(vendor_id=current_user.id).order_by(OrderNegotiation.created_at.desc()).all()
    else:
        orders = OrderNegotiation.query.filter(
            OrderNegotiation.requires_dispatch == True,
            (
                (OrderNegotiation.rider_id == current_user.id) |
                ((OrderNegotiation.rider_id == None) & (OrderNegotiation.dispatch_locked == False))
            )
        ).order_by(OrderNegotiation.created_at.desc()).all()

    return render_template('dashboard.html', orders=orders)


@app.route('/order/<order_ref>')
@login_required
def order_detail(order_ref):
    order = OrderNegotiation.query.filter_by(order_ref=order_ref).first_or_404()
    is_participant = (
        current_user.role == 'admin' or
        current_user.id in [order.customer_id, order.vendor_id, order.rider_id] or
        (current_user.role == 'rider' and order.rider_id is None and order.requires_dispatch and not order.dispatch_locked)
    )
    if not is_participant:
        abort(403)

    # Riders in customer's location / service zone
    nearby_riders = User.query.filter_by(role='rider', is_verified=True, is_suspended=False).all()

    logs = json.loads(order.negotiation_log or '[]')
    thread_messages = json.loads(order.order_messages_json or '[]')
    bundle_items = json.loads(order.bundle_items_json or '[]')
    return render_template(
        'order_detail.html',
        order=order,
        logs=logs,
        thread_messages=thread_messages,
        bundle_items=bundle_items,
        nearby_riders=nearby_riders
    )


@app.route('/order/<int:order_id>/set-meet-link', methods=['POST'])
@login_required
def set_order_meet_link(order_id):
    order = OrderNegotiation.query.get_or_404(order_id)
    meet_url = request.form.get('meet_room_url', '').strip() or GOOGLE_MEET_BASE_URL
    if not meet_url.startswith('https://'):
        meet_url = GOOGLE_MEET_BASE_URL
    order.meet_room_url = meet_url
    db.session.commit()
    record_platform_event("CALL", f"Order {order.order_ref}: Updated Google Meet room link ({meet_url}).")
    notify_order_parties(
        order,
        f"Google Meet Call Link Ready - Order {order.order_ref}",
        body_for_customer=f"Hello {order.customer.full_name},\nJoin the Google Meet voice/video call for order {order.order_ref}: {meet_url}",
        body_for_vendor=f"Hello {order.vendor.full_name},\nGoogle Meet link for order {order.order_ref}: {meet_url}" if order.vendor else None,
        body_for_rider=f"Hello {order.rider.full_name},\nGoogle Meet link for order {order.order_ref}: {meet_url}" if order.rider else None
    )
    flash("Google Meet link saved and shared with order participants!", "success")
    return redirect(url_for('order_detail', order_ref=order.order_ref))


@app.route('/order/<int:order_id>/reassign-rider', methods=['POST'])
@login_required
def reassign_order_rider(order_id):
    """
    Allows a customer who has paid into escrow to select/switch to another verified rider in their location
    if the current rider is still on a delivery trip and receipt hasn't been confirmed yet.
    """
    order = OrderNegotiation.query.get_or_404(order_id)
    if order.customer_id != current_user.id:
        flash("Only the customer who placed this order can switch riders.", "danger")
        return redirect(url_for('dashboard'))

    if order.payment_status != 'escrow_held':
        flash("You can switch riders once payment is in escrow and delivery is not yet confirmed.", "warning")
        return redirect(url_for('order_detail', order_ref=order.order_ref))

    new_rider = User.query.filter_by(id=int(request.form.get('new_rider_id')), role='rider', is_verified=True, is_suspended=False).first_or_404()
    old_rider = order.rider

    order.rider_id = new_rider.id
    order.dispatch_locked = True
    order.rider_price_status = 'agreed'
    db.session.commit()

    record_platform_event(
        "DISPATCH",
        f"Order {order.order_ref}: Customer switched dispatch rider to {new_rider.full_name} ({new_rider.service_zone}) before delivery confirmation.",
        severity="warning"
    )
    send_async_email(
        new_rider.email,
        f"Assigned Dispatch Order {order.order_ref} - Kartelog",
        f"Hello {new_rider.full_name},\nCustomer {current_user.full_name} selected you for delivery {order.order_ref} ({order.pickup_address} -> {order.delivery_address}). Net payout: NGN {order.rider_net_payout:,.2f}."
    )
    if old_rider:
        send_async_email(
            old_rider.email,
            f"Dispatch Reassigned on Order {order.order_ref}",
            f"Hello {old_rider.full_name},\nCustomer {current_user.full_name} reassigned order {order.order_ref} to another available rider before delivery confirmation."
        )
    flash(f"Dispatch rider switched to {new_rider.full_name} ({new_rider.service_zone})!", "success")
    return redirect(url_for('order_detail', order_ref=order.order_ref))


@app.route('/order/<int:order_id>/message', methods=['POST'])
@login_required
def post_order_message(order_id):
    order = OrderNegotiation.query.get_or_404(order_id)
    raw_msg = request.form.get('message', '').strip()
    if not raw_msg:
        return redirect(url_for('order_detail', order_ref=order.order_ref))

    safe_msg = raw_msg if order.payment_status in ['escrow_held', 'released'] else sanitize_anti_poaching(raw_msg)
    msgs = json.loads(order.order_messages_json or '[]')
    msgs.append({
        "sender": current_user.full_name,
        "role": current_user.role.title(),
        "text": safe_msg,
        "time": datetime.utcnow().strftime("%Y-%m-%d %H:%M")
    })
    order.order_messages_json = json.dumps(msgs)
    db.session.commit()
    record_platform_event("CHAT", f"Order {order.order_ref}: In-app message posted by {current_user.full_name}.")
    notify_order_parties(
        order,
        f"New Message on Order {order.order_ref}",
        body_for_customer=f"{current_user.full_name} wrote on {order.order_ref}: {safe_msg}" if current_user.id != order.customer_id else None,
        body_for_vendor=f"{current_user.full_name} wrote on {order.order_ref}: {safe_msg}" if (order.vendor and current_user.id != order.vendor_id) else None,
        body_for_rider=f"{current_user.full_name} wrote on {order.order_ref}: {safe_msg}" if (order.rider and current_user.id != order.rider_id) else None
    )
    return redirect(url_for('order_detail', order_ref=order.order_ref))


@app.route('/order/<int:order_id>/reorder', methods=['POST'])
@login_required
def reorder_order(order_id):
    old = OrderNegotiation.query.get_or_404(order_id)
    if old.customer_id != current_user.id:
        abort(403)

    if old.order_mode == 'standalone_dispatch':
        new_order = OrderNegotiation(
            order_mode='standalone_dispatch',
            customer_id=current_user.id,
            item_summary=old.item_summary,
            pickup_address=old.pickup_address,
            delivery_address=old.delivery_address,
            item_price_status='na',
            requires_dispatch=True,
            customer_rider_offer=old.agreed_rider_price or old.customer_rider_offer,
            rider_bargain_rounds=1,
            rider_price_status='open',
            negotiation_log=json.dumps([{
                "sender": current_user.full_name,
                "role": "Customer (Repeat Dispatch)",
                "note": f"Reordered from {old.order_ref}",
                "time": datetime.utcnow().strftime("%H:%M")
            }])
        )
        db.session.add(new_order)
        db.session.commit()
        record_platform_event("ORDER", f"Repeated dispatch order {new_order.order_ref} from {old.order_ref}.")
        flash(f"Repeat dispatch order {new_order.order_ref} created!", "success")
        return redirect(url_for('order_detail', order_ref=new_order.order_ref))

    if old.listing_id:
        listing = Listing.query.get(old.listing_id)
        if not listing or not listing.is_active or (listing.listing_type == 'product' and (listing.stock_qty or 0) < (old.quantity_requested or 1)):
            flash("Listing is out of stock or unavailable for instant reorder.", "warning")
            return redirect(url_for('dashboard'))

        qty_req = old.quantity_requested or 1
        total_base = round(listing.base_price * qty_req, 2)
        new_order = OrderNegotiation(
            order_mode='marketplace',
            customer_id=current_user.id,
            vendor_id=listing.vendor_id,
            listing_id=listing.id,
            item_summary=f"{listing.title} x{qty_req} ({listing.listing_type.title()})",
            quantity_requested=qty_req,
            pickup_address=listing.vendor.business_address or "Verified Vendor Store",
            delivery_address=old.delivery_address,
            original_item_price=total_base,
            customer_item_offer=total_base,
            agreed_item_price=total_base,
            item_bargain_rounds=1,
            item_price_status='agreed',
            requires_dispatch=old.requires_dispatch,
            customer_rider_offer=old.agreed_rider_price or old.customer_rider_offer,
            rider_price_status='open' if old.requires_dispatch else 'na',
            order_status='negotiating' if old.requires_dispatch else 'ready_to_pay',
            negotiation_log=json.dumps([{
                "sender": current_user.full_name,
                "role": "Customer (Reorder)",
                "note": f"One-click reorder from {old.order_ref}",
                "time": datetime.utcnow().strftime("%H:%M")
            }])
        )
        db.session.add(new_order)
        db.session.commit()
        record_platform_event("ORDER", f"One-click reorder {new_order.order_ref} created from {old.order_ref}.")
        flash(f"Reorder {new_order.order_ref} created!", "success")
        return redirect(url_for('order_detail', order_ref=new_order.order_ref))

    return redirect(url_for('dashboard'))


@app.route('/wallet')
@login_required
def wallet_ledger():
    if current_user.role == 'vendor':
        settled_orders = OrderNegotiation.query.filter_by(vendor_id=current_user.id, payment_status='released').order_by(OrderNegotiation.created_at.desc()).all()
        escrow_orders = OrderNegotiation.query.filter_by(vendor_id=current_user.id, payment_status='escrow_held').order_by(OrderNegotiation.created_at.desc()).all()
        total_net = sum(o.vendor_net_payout for o in settled_orders)
        total_fees = sum(o.kartelog_item_fee for o in settled_orders)
        pending_escrow = sum(o.vendor_net_payout for o in escrow_orders)
    elif current_user.role == 'rider':
        settled_orders = OrderNegotiation.query.filter_by(rider_id=current_user.id, payment_status='released').order_by(OrderNegotiation.created_at.desc()).all()
        escrow_orders = OrderNegotiation.query.filter_by(rider_id=current_user.id, payment_status='escrow_held').order_by(OrderNegotiation.created_at.desc()).all()
        total_net = sum(o.rider_net_payout for o in settled_orders)
        total_fees = sum(o.kartelog_rider_fee for o in settled_orders)
        pending_escrow = sum(o.rider_net_payout for o in escrow_orders)
    else:
        settled_orders = OrderNegotiation.query.filter_by(customer_id=current_user.id, payment_status='released').order_by(OrderNegotiation.created_at.desc()).all()
        escrow_orders = OrderNegotiation.query.filter_by(customer_id=current_user.id, payment_status='escrow_held').order_by(OrderNegotiation.created_at.desc()).all()
        total_net = sum(o.total_paid for o in settled_orders)
        total_fees = sum(o.kartelog_item_fee + o.kartelog_rider_fee for o in settled_orders)
        pending_escrow = sum(o.total_paid for o in escrow_orders)

    return render_template(
        'wallet_ledger.html',
        settled_orders=settled_orders,
        escrow_orders=escrow_orders,
        total_net=total_net,
        total_fees=total_fees,
        pending_escrow=pending_escrow
    )


@app.route('/wallet/export-csv')
@login_required
def export_wallet_csv():
    if current_user.role == 'vendor':
        rows_data = OrderNegotiation.query.filter_by(vendor_id=current_user.id).order_by(OrderNegotiation.created_at.desc()).all()
    elif current_user.role == 'rider':
        rows_data = OrderNegotiation.query.filter_by(rider_id=current_user.id).order_by(OrderNegotiation.created_at.desc()).all()
    else:
        rows_data = OrderNegotiation.query.filter_by(customer_id=current_user.id).order_by(OrderNegotiation.created_at.desc()).all()

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Order Ref", "Summary", "Qty", "Total Paid (NGN)", "Vendor Net 95%", "Rider Net 95%", "Kartelog 5% Fee", "Payment Status", "Date"])
    for o in rows_data:
        writer.writerow([
            o.order_ref, o.item_summary, o.quantity_requested, o.total_paid,
            o.vendor_net_payout, o.rider_net_payout,
            round((o.kartelog_item_fee or 0) + (o.kartelog_rider_fee or 0), 2),
            o.payment_status, o.created_at.strftime("%Y-%m-%d %H:%M")
        ])

    record_platform_event("EXPORT", f"Exported wallet CSV ledger ({len(rows_data)} orders).")
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=kartelog_wallet_ledger.csv"}
    )


@app.route('/settings', methods=['GET', 'POST'])
@login_required
def profile_settings():
    if request.method == 'POST':
        current_user.full_name = request.form.get('full_name', current_user.full_name).strip()
        current_user.phone = request.form.get('phone', current_user.phone).strip()
        current_user.saved_delivery_address = request.form.get('saved_delivery_address', '').strip()
        current_user.secondary_delivery_address = request.form.get('secondary_delivery_address', '').strip()
        current_user.service_zone = request.form.get('service_zone', current_user.service_zone).strip()
        current_user.is_online = request.form.get('is_online') == 'on'

        if current_user.role in ['vendor', 'rider']:
            current_user.business_address = request.form.get('business_address', current_user.business_address).strip()
            try:
                current_user.business_lat = float(request.form.get('business_lat', current_user.business_lat))
                current_user.business_lng = float(request.form.get('business_lng', current_user.business_lng))
            except ValueError:
                pass

        new_pw = request.form.get('new_password', '').strip()
        if new_pw:
            current_user.password_hash = generate_password_hash(new_pw)

        db.session.commit()
        record_platform_event("SETTINGS", f"Updated account profile & availability settings (Online: {current_user.is_online}).")
        flash("Settings saved successfully!", "success")
        return redirect(url_for('profile_settings'))

    return render_template('profile_settings.html')


@app.route('/terms-and-escrow')
def legal_escrow_policy():
    return render_template('legal_escrow_policy.html')


@app.route('/submit-kyc', methods=['POST'])
@login_required
def submit_kyc():
    if current_user.role not in ['vendor', 'rider']:
        return redirect(url_for('dashboard'))

    current_user.business_name = request.form.get('business_name', '').strip()
    current_user.business_address = request.form.get('business_address', '').strip()
    current_user.service_zone = request.form.get('service_zone', current_user.service_zone or 'Lekki / Lagos').strip()
    try:
        current_user.business_lat = float(request.form.get('business_lat', 6.4698))
        current_user.business_lng = float(request.form.get('business_lng', 3.5852))
    except ValueError:
        pass

    current_user.bank_code = request.form.get('bank_code', '').strip()
    current_user.bank_name = request.form.get('bank_name', '').strip()
    current_user.account_number = request.form.get('account_number', '').strip()

    resolved = resolve_nuban_account(current_user.account_number, current_user.bank_code)
    if resolved.get('status'):
        current_user.account_name = resolved['data']['account_name']
        current_user.paystack_recipient_code = create_paystack_recipient(
            current_user.account_name, current_user.account_number, current_user.bank_code
        )

    id_file = request.files.get('kyc_id_doc')
    if id_file and id_file.filename and allowed_file(id_file.filename):
        fname = f"id_{current_user.id}_{uuid.uuid4().hex[:6]}_{secure_filename(id_file.filename)}"
        id_file.save(os.path.join(app.config['UPLOAD_FOLDER'], fname))
        current_user.kyc_id_doc = fname

    cac_file = request.files.get('kyc_cac_doc')
    if cac_file and cac_file.filename and allowed_file(cac_file.filename):
        fname = f"cac_{current_user.id}_{uuid.uuid4().hex[:6]}_{secure_filename(cac_file.filename)}"
        cac_file.save(os.path.join(app.config['UPLOAD_FOLDER'], fname))
        current_user.kyc_cac_doc = fname

    current_user.verification_status = 'pending'
    db.session.commit()
    record_platform_event(
        "KYC",
        f"Submitted KYC, GPS ({current_user.business_lat}, {current_user.business_lng}), and bank account {current_user.account_number} ({current_user.bank_name}).",
        severity="warning"
    )
    send_async_email(
        current_user.email,
        "Kartelog KYC Verification Submitted",
        f"Hello {current_user.full_name},\nWe received your KYC documents, live GPS coordinates, and payout bank details ({current_user.bank_name} - {current_user.account_number}). SuperAdmin review is underway."
    )
    for adm in User.query.filter_by(role='admin').all():
        send_async_email(
            adm.email,
            f"New KYC Submission: {current_user.full_name} ({current_user.role.upper()})",
            f"User {current_user.full_name} ({current_user.email}) submitted KYC for {current_user.business_name}. Review at /superadmin."
        )
    flash("KYC documents, live business GPS location, and payout bank account submitted for verification!", "info")
    return redirect(url_for('dashboard'))


@app.route('/vendor/create-listing', methods=['POST'])
@login_required
def create_listing():
    if current_user.role != 'vendor' or not current_user.is_verified:
        flash("Only KYC-verified vendors can publish products or services.", "danger")
        return redirect(url_for('dashboard'))

    img_file = request.files.get('image_file')
    image_url = request.form.get('image_url') or 'https://images.unsplash.com/photo-1505740420928-5e560c06d30e?w=600'
    if img_file and img_file.filename and allowed_file(img_file.filename):
        fname = f"prod_{uuid.uuid4().hex[:6]}_{secure_filename(img_file.filename)}"
        img_file.save(os.path.join(app.config['UPLOAD_FOLDER'], fname))
        image_url = f"/static/uploads/{fname}"

    raw_qty = request.form.get('stock_qty', '25')
    try:
        stock_qty = max(1, int(raw_qty))
    except ValueError:
        stock_qty = 25

    min_price_raw = request.form.get('min_bargain_price', '').strip()
    min_bargain_price = float(min_price_raw) if min_price_raw else None

    listing = Listing(
        vendor_id=current_user.id,
        title=request.form.get('title', '').strip(),
        listing_type=request.form.get('listing_type', 'product'),
        category=request.form.get('category', 'General').strip(),
        description=request.form.get('description', '').strip(),
        base_price=float(request.form.get('base_price', 0)),
        min_bargain_price=min_bargain_price,
        stock_qty=stock_qty,
        is_featured=request.form.get('is_featured') == 'on',
        image_url=image_url
    )
    db.session.add(listing)
    db.session.commit()
    record_platform_event("LISTING", f"Published {listing.listing_type} '{listing.title}' (Qty: {stock_qty}) at NGN {listing.base_price:,.2f}.")
    send_async_email(
        current_user.email,
        f"Listing Published: {listing.title}",
        f"Hello {current_user.full_name},\nYour {listing.listing_type} '{listing.title}' is now live on Kartelog at NGN {listing.base_price:,.2f} (Stock: {stock_qty})."
    )
    flash("Product/Service published to Kartelog Marketplace!", "success")
    return redirect(url_for('dashboard'))


# ==============================================================================
# MULTI-ROUND BARGAINING, STANDALONE DISPATCH, PROOF PHOTOS & ESCROW PAYOUTS
# ==============================================================================

@app.route('/order/initiate', methods=['POST'])
@login_required
def initiate_order():
    order_mode = request.form.get('order_mode', 'marketplace')
    delivery_address = request.form.get('delivery_address', '').strip()
    customer_rider_offer = float(request.form.get('customer_rider_offer', 0) or 0)
    scheduled_slot = request.form.get('scheduled_slot', '').strip() or None
    note = sanitize_anti_poaching(request.form.get('note', 'Initial offer submitted'))

    if order_mode == 'marketplace':
        listing = Listing.query.get_or_404(int(request.form.get('listing_id')))
        try:
            qty_req = max(1, int(request.form.get('quantity_requested', 1) or 1))
        except ValueError:
            qty_req = 1

        if listing.listing_type == 'product' and qty_req > (listing.stock_qty or 0):
            flash(f"Only {listing.stock_qty} unit(s) of '{listing.title}' available in stock.", "warning")
            return redirect(url_for('index'))

        total_base_for_qty = round(listing.base_price * qty_req, 2)
        buy_instant = request.form.get('buy_instant') == '1'
        customer_item_offer = total_base_for_qty if buy_instant else float(request.form.get('customer_item_offer', total_base_for_qty) or total_base_for_qty)

        if listing.min_bargain_price is not None and not buy_instant:
            min_total_floor = round(listing.min_bargain_price * qty_req, 2)
            if customer_item_offer < min_total_floor:
                flash(f"Minimum offer for {qty_req} unit(s) is NGN {min_total_floor:,.2f}.", "warning")
                return redirect(url_for('index'))

        requires_dispatch = request.form.get('requires_dispatch') == 'yes'
        item_status = 'agreed' if customer_item_offer >= total_base_for_qty else 'negotiating'
        agreed_item = total_base_for_qty if item_status == 'agreed' else 0.0
        initial_order_status = 'ready_to_pay' if (item_status == 'agreed' and not requires_dispatch) else 'negotiating'

        log_entry = [{
            "sender": current_user.full_name,
            "role": "Customer",
            "item_offer": customer_item_offer,
            "quantity": qty_req,
            "rider_offer": customer_rider_offer if requires_dispatch else 0,
            "note": "Instant Listed Price Accepted" if buy_instant else note,
            "time": datetime.utcnow().strftime("%H:%M")
        }]

        order = OrderNegotiation(
            order_mode='marketplace',
            customer_id=current_user.id,
            vendor_id=listing.vendor_id,
            listing_id=listing.id,
            item_summary=f"{listing.title} x{qty_req} ({listing.listing_type.title()})",
            quantity_requested=qty_req,
            pickup_address=listing.vendor.business_address or "Verified Vendor Store",
            delivery_address=delivery_address,
            scheduled_slot=scheduled_slot,
            original_item_price=total_base_for_qty,
            customer_item_offer=customer_item_offer,
            agreed_item_price=agreed_item,
            item_bargain_rounds=1,
            item_price_status=item_status,
            requires_dispatch=requires_dispatch,
            customer_rider_offer=customer_rider_offer if requires_dispatch else 0,
            rider_price_status='open' if requires_dispatch else 'na',
            order_status=initial_order_status,
            negotiation_log=json.dumps(log_entry)
        )
        db.session.add(order)
        db.session.commit()
        record_platform_event(
            "NEGOTIATION",
            f"Order {order.order_ref} initiated on '{listing.title}' (Qty: {qty_req}, Item offer: NGN {customer_item_offer:,.2f}, Rider offer: NGN {customer_rider_offer:,.2f})."
        )
        notify_order_parties(
            order,
            f"Order {order.order_ref} Initiated - {listing.title}",
            body_for_customer=f"Hello {current_user.full_name},\nYour order {order.order_ref} for {order.item_summary} is active (Offer: NGN {customer_item_offer:,.2f}).",
            body_for_vendor=f"Hello {listing.vendor.full_name},\nNew order {order.order_ref} from {current_user.full_name} on '{listing.title}' x{qty_req}. Offer: NGN {customer_item_offer:,.2f}. Log in to respond."
        )
        if requires_dispatch:
            for rdr in User.query.filter_by(role='rider', is_verified=True, is_online=True, is_suspended=False).all():
                send_async_email(
                    rdr.email,
                    f"New Dispatch Request {order.order_ref} (Offer: NGN {customer_rider_offer:,.2f})",
                    f"Hello {rdr.full_name},\nA dispatch delivery from {order.pickup_address} to {order.delivery_address} is open with customer offer NGN {customer_rider_offer:,.2f}."
                )
    else:
        item_summary = request.form.get('item_summary', '').strip()
        pickup_address = request.form.get('pickup_address', '').strip()
        log_entry = [{
            "sender": current_user.full_name,
            "role": "Customer (Standalone Dispatch)",
            "item_offer": 0,
            "rider_offer": customer_rider_offer,
            "note": note,
            "time": datetime.utcnow().strftime("%H:%M")
        }]
        order = OrderNegotiation(
            order_mode='standalone_dispatch',
            customer_id=current_user.id,
            item_summary=item_summary,
            pickup_address=pickup_address,
            delivery_address=delivery_address,
            scheduled_slot=scheduled_slot,
            item_price_status='na',
            requires_dispatch=True,
            customer_rider_offer=customer_rider_offer,
            rider_bargain_rounds=1,
            rider_price_status='open',
            negotiation_log=json.dumps(log_entry)
        )
        db.session.add(order)
        db.session.commit()
        record_platform_event(
            "NEGOTIATION",
            f"Standalone Dispatch {order.order_ref} created for '{item_summary}' with rider offer NGN {customer_rider_offer:,.2f}."
        )
        send_async_email(
            current_user.email,
            f"Standalone Dispatch {order.order_ref} Created",
            f"Hello {current_user.full_name},\nYour dispatch request {order.order_ref} ({item_summary}) from {pickup_address} to {delivery_address} with offer NGN {customer_rider_offer:,.2f} has been broadcast to verified riders."
        )
        for rdr in User.query.filter_by(role='rider', is_verified=True, is_online=True, is_suspended=False).all():
            send_async_email(
                rdr.email,
                f"New Standalone Dispatch {order.order_ref} (Offer: NGN {customer_rider_offer:,.2f})",
                f"Hello {rdr.full_name},\nNew pickup at {pickup_address} -> {delivery_address} ({item_summary}). Proposed rider fee: NGN {customer_rider_offer:,.2f}. Log in to accept or counter."
            )

    flash(f"Order {order.order_ref} created! Bargain, track live GPS, or pay via escrow.", "success")
    return redirect(url_for('order_detail', order_ref=order.order_ref))


@app.route('/order/<int:order_id>/negotiate', methods=['POST'])
@login_required
def negotiate_price(order_id):
    order = OrderNegotiation.query.get_or_404(order_id)
    target = request.form.get('target')
    decision = request.form.get('decision')
    offer_amount = float(request.form.get('offer_amount', 0) or 0)
    note = sanitize_anti_poaching(request.form.get('note', ''))
    logs = json.loads(order.negotiation_log or '[]')

    if target == 'item':
        is_allowed_item_party = (
            current_user.id == order.customer_id or
            (current_user.role == 'vendor' and current_user.is_verified and current_user.id == order.vendor_id)
        )
        if not is_allowed_item_party:
            flash("Only the customer or the verified vendor for this order can negotiate item prices.", "danger")
            return redirect(url_for('order_detail', order_ref=order.order_ref))

        if decision == 'accept':
            final_price = offer_amount if offer_amount > 0 else (
                order.vendor_item_counter if current_user.id == order.customer_id and order.vendor_item_counter > 0
                else (order.customer_item_offer if order.customer_item_offer > 0 else order.original_item_price)
            )
            order.agreed_item_price = final_price
            order.item_price_status = 'agreed'
            logs.append({
                "sender": current_user.full_name,
                "role": current_user.role.title(),
                "note": f"ACCEPTED Item Price: NGN {final_price:,.2f}. {note}".strip(),
                "time": datetime.utcnow().strftime("%H:%M")
            })
            record_platform_event("NEGOTIATION", f"Order {order.order_ref}: Item price agreed at NGN {final_price:,.2f}.", severity="success")
        else:
            order.item_bargain_rounds += 1
            if current_user.id == order.customer_id:
                order.customer_item_offer = offer_amount
            else:
                order.vendor_item_counter = offer_amount
            order.offer_expires_at = datetime.utcnow() + timedelta(hours=24)
            logs.append({
                "sender": current_user.full_name,
                "role": current_user.role.title(),
                "note": f"Round {order.item_bargain_rounds} Item Counter: NGN {offer_amount:,.2f}. {note}".strip(),
                "time": datetime.utcnow().strftime("%H:%M")
            })
            record_platform_event("NEGOTIATION", f"Order {order.order_ref}: Round {order.item_bargain_rounds} item counter NGN {offer_amount:,.2f}.")

    elif target == 'rider':
        is_verified_rider = (current_user.role == 'rider' and current_user.is_verified)
        is_order_customer = (current_user.id == order.customer_id)
        if not (is_order_customer or is_verified_rider):
            flash("Only the customer or a KYC-verified dispatch rider can negotiate delivery fees.", "danger")
            return redirect(url_for('order_detail', order_ref=order.order_ref))

        if is_verified_rider and order.dispatch_locked and order.rider_id != current_user.id:
            flash("This dispatch order has already been accepted and closed by another rider.", "warning")
            return redirect(url_for('dashboard'))

        if decision == 'accept':
            if is_verified_rider:
                if order.rider_id and order.rider_id != current_user.id and order.dispatch_locked:
                    flash("This order is already closed by another rider.", "warning")
                    return redirect(url_for('dashboard'))
                order.rider_id = current_user.id
                order.dispatch_locked = True
                final_fee = offer_amount if offer_amount > 0 else (
                    order.customer_rider_offer if order.customer_rider_offer > 0 else order.rider_counter_offer
                )
            else:
                final_fee = offer_amount if offer_amount > 0 else (
                    order.rider_counter_offer if order.rider_counter_offer > 0 else order.customer_rider_offer
                )

            order.agreed_rider_price = final_fee
            order.rider_price_status = 'agreed'
            close_note = " (Dispatch closed to other riders)" if order.dispatch_locked else ""
            logs.append({
                "sender": current_user.full_name,
                "role": current_user.role.title(),
                "note": f"ACCEPTED Dispatch Fee: NGN {final_fee:,.2f}{close_note}. {note}".strip(),
                "time": datetime.utcnow().strftime("%H:%M")
            })
            record_platform_event(
                "NEGOTIATION",
                f"Order {order.order_ref}: Dispatch fee agreed at NGN {final_fee:,.2f}{close_note}.",
                severity="success"
            )
        else:
            if is_verified_rider and not order.rider_id:
                order.rider_id = current_user.id
            order.rider_bargain_rounds += 1
            order.rider_price_status = 'negotiating'
            if is_order_customer:
                order.customer_rider_offer = offer_amount
            else:
                order.rider_counter_offer = offer_amount
            logs.append({
                "sender": current_user.full_name,
                "role": current_user.role.title(),
                "note": f"Round {order.rider_bargain_rounds} Dispatch Counter: NGN {offer_amount:,.2f}. {note}".strip(),
                "time": datetime.utcnow().strftime("%H:%M")
            })
            record_platform_event("NEGOTIATION", f"Order {order.order_ref}: Round {order.rider_bargain_rounds} rider counter NGN {offer_amount:,.2f}.")

    item_ready = order.item_price_status in ['agreed', 'na']
    rider_ready = (not order.requires_dispatch) or (order.rider_price_status == 'agreed')
    if item_ready and rider_ready and order.payment_status == 'unpaid':
        order.order_status = 'ready_to_pay'

    order.negotiation_log = json.dumps(logs)
    db.session.commit()
    socketio.emit('order_updated', {'order_id': order.id, 'order_ref': order.order_ref}, room=f"order_{order.id}")
    last_log = logs[-1]['note'] if logs else 'Price negotiation updated'
    notify_order_parties(
        order,
        f"Negotiation Update on Order {order.order_ref}",
        body_for_customer=f"Hello {order.customer.full_name},\nUpdate on {order.order_ref}: {last_log}. Current status: {order.order_status.replace('_', ' ').upper()}.",
        body_for_vendor=f"Hello {order.vendor.full_name},\nUpdate on {order.order_ref}: {last_log}." if order.vendor else None,
        body_for_rider=f"Hello {order.rider.full_name},\nUpdate on {order.order_ref}: {last_log}." if order.rider else None
    )
    flash("Negotiation update recorded and emailed to all parties!", "success")
    return redirect(url_for('order_detail', order_ref=order.order_ref))


@app.route('/order/<int:order_id>/proof-photo', methods=['POST'])
@login_required
def upload_proof_photo(order_id):
    order = OrderNegotiation.query.get_or_404(order_id)
    if current_user.id != order.rider_id and current_user.role != 'admin':
        flash("Only the assigned rider can upload pickup/delivery proof photos.", "danger")
        return redirect(url_for('order_detail', order_ref=order.order_ref))

    stage = request.form.get('stage', 'delivery')
    photo = request.files.get('proof_file')
    if photo and photo.filename and allowed_file(photo.filename):
        fname = f"proof_{stage}_{order.id}_{uuid.uuid4().hex[:6]}_{secure_filename(photo.filename)}"
        photo.save(os.path.join(app.config['UPLOAD_FOLDER'], fname))
        rel_url = f"/static/uploads/{fname}"
        if stage == 'pickup':
            order.pickup_proof_img = rel_url
            order.order_status = 'in_transit'
        else:
            order.delivery_proof_img = rel_url
        db.session.commit()
        record_platform_event("DISPATCH", f"Order {order.order_ref}: Rider uploaded {stage} proof photo.")
        notify_order_parties(
            order,
            f"Dispatch {stage.title()} Proof Uploaded - {order.order_ref}",
            body_for_customer=f"Hello {order.customer.full_name},\nYour dispatch rider uploaded {stage} proof for {order.order_ref}.",
            body_for_vendor=f"Hello {order.vendor.full_name},\nRider uploaded {stage} proof for {order.order_ref}." if order.vendor else None
        )
        flash(f"{stage.title()} proof photo uploaded!", "success")

    return redirect(url_for('order_detail', order_ref=order.order_ref))


@app.route('/api/order/<int:order_id>/verify-payment', methods=['POST'])
@login_required
def verify_order_payment(order_id):
    order = OrderNegotiation.query.get_or_404(order_id)
    data = request.get_json() or {}
    reference = data.get('reference', '')

    total_expected = round((order.agreed_item_price or 0) + (order.agreed_rider_price or 0), 2)
    verified, msg = verify_paystack_transaction_server(reference, total_expected)
    if not verified:
        record_platform_event("ESCROW", f"Payment verification failed for {order.order_ref}: {msg}", severity="critical")
        return jsonify({"status": "error", "message": msg}), 400

    item_fee = round((order.agreed_item_price or 0) * PLATFORM_COMMISSION_RATE, 2)
    vendor_net = round((order.agreed_item_price or 0) - item_fee, 2)
    rider_fee = round((order.agreed_rider_price or 0) * PLATFORM_COMMISSION_RATE, 2)
    rider_net = round((order.agreed_rider_price or 0) - rider_fee, 2)

    order.paystack_ref = reference
    order.total_paid = total_expected
    order.kartelog_item_fee = item_fee
    order.vendor_net_payout = vendor_net
    order.kartelog_rider_fee = rider_fee
    order.rider_net_payout = rider_net
    order.payment_status = 'escrow_held'
    order.order_status = 'paid_in_escrow'

    bundle_items = json.loads(order.bundle_items_json or '[]')
    if bundle_items:
        for bi in bundle_items:
            lst = Listing.query.get(bi.get('listing_id'))
            if lst and lst.listing_type == 'product':
                lst.stock_qty = max(0, (lst.stock_qty or 0) - int(bi.get('qty', 1)))
                if lst.stock_qty == 0:
                    lst.is_active = False
    elif order.listing and order.listing.listing_type == 'product':
        current_stock = order.listing.stock_qty or 0
        req_qty = order.quantity_requested or 1
        order.listing.stock_qty = max(0, current_stock - req_qty)
        if order.listing.stock_qty == 0:
            order.listing.is_active = False

    db.session.commit()

    record_platform_event(
        "ESCROW",
        f"Order {order.order_ref}: NGN {total_expected:,.2f} locked in Paystack Escrow (Ref: {reference}). Kartelog 5% fee: NGN {(item_fee + rider_fee):,.2f}.",
        severity="success"
    )
    notify_order_parties(
        order,
        f"Paystack Escrow Funded - {order.order_ref}",
        body_for_customer=f"Hello {order.customer.full_name},\nYour payment of NGN {total_expected:,.2f} (Ref: {reference}) is locked in Kartelog Escrow. Your 6-digit Delivery OTP is {order.delivery_otp}. You can view riders in your location or switch riders if needed before confirming delivery.",
        body_for_vendor=f"Hello {order.vendor.full_name},\nEscrow funded for {order.order_ref}! Your 95% net payout (NGN {vendor_net:,.2f} after 5% Kartelog fee) will release upon delivery confirmation." if order.vendor else None,
        body_for_rider=f"Hello {order.rider.full_name},\nEscrow funded for {order.order_ref}! Your 95% net payout (NGN {rider_net:,.2f} after 5% Kartelog fee) will release upon delivery confirmation." if order.rider else None
    )
    return jsonify({"status": "success", "message": "Payment verified & held in Kartelog Escrow!"})


@app.route('/order/<int:order_id>/confirm-delivery', methods=['POST'])
@login_required
def confirm_delivery_release_funds(order_id):
    order = OrderNegotiation.query.get_or_404(order_id)
    if order.customer_id != current_user.id:
        flash("Only the order owner can confirm receipt and release payouts.", "danger")
        return redirect(url_for('dashboard'))

    if order.payment_status != 'escrow_held':
        flash("Order funds are not currently held in escrow.", "warning")
        return redirect(url_for('order_detail', order_ref=order.order_ref))

    entered_otp = request.form.get('delivery_otp', '').strip()
    if entered_otp != order.delivery_otp:
        flash("Invalid or missing 6-digit Delivery OTP. Enter the OTP shown on your order to release funds.", "danger")
        return redirect(url_for('order_detail', order_ref=order.order_ref))

    if order.requires_dispatch and order.rider and order.rider_net_payout > 0:
        initiate_paystack_transfer(
            order.rider_net_payout,
            order.rider.paystack_recipient_code,
            f"Kartelog Rider Payout (95%) for {order.order_ref}"
        )

    if order.vendor and order.vendor_net_payout > 0:
        initiate_paystack_transfer(
            order.vendor_net_payout,
            order.vendor.paystack_recipient_code,
            f"Kartelog Vendor Payout (95%) for {order.order_ref}"
        )

    order.payment_status = 'released'
    order.order_status = 'delivered_confirmed'
    db.session.commit()

    record_platform_event(
        "PAYOUT",
        f"Order {order.order_ref} CONFIRMED with OTP! Sent NGN {order.rider_net_payout:,.2f} to Rider & NGN {order.vendor_net_payout:,.2f} to Vendor; retained 5% Kartelog fee (NGN {(order.kartelog_item_fee + order.kartelog_rider_fee):,.2f}).",
        severity="success"
    )
    notify_order_parties(
        order,
        f"Delivery Confirmed & Payouts Released - {order.order_ref}",
        body_for_customer=f"Hello {order.customer.full_name},\nThank you for confirming delivery of {order.order_ref}. Escrow funds have been released.",
        body_for_vendor=f"Hello {order.vendor.full_name},\nDelivery confirmed for {order.order_ref}! Your 95% payout of NGN {order.vendor_net_payout:,.2f} (after 5% Kartelog fee of NGN {order.kartelog_item_fee:,.2f}) has been sent to {order.vendor.bank_name} ({order.vendor.account_number})." if order.vendor else None,
        body_for_rider=f"Hello {order.rider.full_name},\nDelivery confirmed for {order.order_ref}! Your 95% payout of NGN {order.rider_net_payout:,.2f} (after 5% Kartelog fee of NGN {order.kartelog_rider_fee:,.2f}) has been sent to {order.rider.bank_name} ({order.rider.account_number})." if order.rider else None
    )
    flash(
        f"Delivery Confirmed! NGN {order.rider_net_payout:,.2f} transferred to Rider & NGN {order.vendor_net_payout:,.2f} to Vendor (5% Kartelog commission deducted).",
        "success"
    )
    return redirect(url_for('order_detail', order_ref=order.order_ref))


@app.route('/order/<int:order_id>/review', methods=['POST'])
@login_required
def submit_order_review(order_id):
    order = OrderNegotiation.query.get_or_404(order_id)
    if order.customer_id != current_user.id or order.payment_status != 'released':
        flash("You can review completed orders.", "warning")
        return redirect(url_for('order_detail', order_ref=order.order_ref))

    rating = max(1, min(5, int(request.form.get('rating', 5))))
    comment = sanitize_anti_poaching(request.form.get('comment', '').strip())
    order.review_rating = rating
    order.review_comment = comment

    if order.vendor:
        total_pts = (order.vendor.rating_avg * order.vendor.rating_count) + rating
        order.vendor.rating_count += 1
        order.vendor.rating_avg = round(total_pts / order.vendor.rating_count, 2)

    db.session.commit()
    record_platform_event("REVIEW", f"Order {order.order_ref} rated {rating}/5 stars by customer.")
    notify_order_parties(
        order,
        f"New {rating}-Star Review on {order.order_ref}",
        body_for_vendor=f"Hello {order.vendor.full_name},\nCustomer {order.customer.full_name} rated {order.order_ref} {rating}/5 stars: '{comment}'." if order.vendor else None,
        body_for_rider=f"Hello {order.rider.full_name},\nCustomer {order.customer.full_name} rated delivery {order.order_ref} {rating}/5 stars." if order.rider else None
    )
    flash("Thank you! Your verified review has been published.", "success")
    return redirect(url_for('order_detail', order_ref=order.order_ref))


# ==============================================================================
# ADVERTISEMENTS PORTAL (₦1,000 MONTHLY | ₦6,000 HALF-YEAR | ₦12,000 FULL YEAR)
# ==============================================================================

@app.route('/advertise', methods=['GET', 'POST'])
def advertise():
    if request.method == 'POST':
        data = request.get_json() or {}
        plan = data.get('plan_type', 'monthly')
        pricing = {
            'monthly': (1000.0, 30),
            'half_year': (6000.0, 182),
            'full_year': (12000.0, 365)
        }
        amount, days = pricing.get(plan, (1000.0, 30))
        ref = data.get('paystack_ref', '')

        verified, msg = verify_paystack_transaction_server(ref, amount)
        if not verified:
            record_platform_event("AD", f"Ad payment verification failed for {data.get('advertiser_email')}: {msg}", severity="critical")
            return jsonify({"status": "error", "message": msg}), 400

        ad = Advertisement(
            advertiser_name=data.get('advertiser_name', '').strip(),
            advertiser_email=data.get('advertiser_email', '').strip(),
            headline=data.get('headline', '').strip(),
            target_url=data.get('target_url', 'https://kartelog.com').strip(),
            banner_image=data.get('banner_image') or 'https://images.unsplash.com/photo-1557804506-669a67965ba0?w=800',
            plan_type=plan,
            amount_paid=amount,
            paystack_ref=ref or f"KTL_AD_{uuid.uuid4().hex[:10].upper()}",
            is_paid=True,
            is_approved=True,
            expires_at=datetime.utcnow() + timedelta(days=days)
        )
        db.session.add(ad)
        db.session.commit()
        record_platform_event(
            "AD",
            f"Broadcast ad '{ad.headline}' by {ad.advertiser_name} ({plan}) paid NGN {amount:,.2f} (Ref: {ad.paystack_ref}).",
            severity="success"
        )
        send_async_email(
            ad.advertiser_email,
            "Kartelog Broadcast Ad Activated!",
            f"Hello {ad.advertiser_name},\nYour advertisement '{ad.headline}' is now live across Kartelog for {days} days."
        )
        return jsonify({"status": "success", "message": "Advertisement paid & live across Kartelog!"})

    return render_template('advertise.html')


# ==============================================================================
# COMPLAINTS, FEEDBACK, GENERAL CUSTOMER CARE & CONTACT US
# ==============================================================================

@app.route('/support', methods=['GET', 'POST'])
def support():
    if request.method == 'POST':
        order_ref = request.form.get('order_ref', '').strip() or None
        t_type = request.form.get('ticket_type', 'customer_care')
        ticket = SupportTicket(
            ticket_type=t_type,
            order_ref=order_ref,
            sender_name=request.form.get('sender_name', '').strip(),
            sender_email=request.form.get('sender_email', '').strip(),
            subject=request.form.get('subject', '').strip(),
            message=request.form.get('message', '').strip()
        )
        if t_type == 'transaction_dispute' and order_ref:
            linked_order = OrderNegotiation.query.filter_by(order_ref=order_ref).first()
            if linked_order and linked_order.payment_status == 'escrow_held':
                linked_order.order_status = 'disputed'

        db.session.add(ticket)
        db.session.commit()

        record_platform_event(
            "SUPPORT",
            f"Ticket {ticket.ticket_ref} [{ticket.ticket_type}] submitted by {ticket.sender_name}: '{ticket.subject}' (Order: {ticket.order_ref or 'N/A'}).",
            severity="warning" if ticket.ticket_type == 'transaction_dispute' else "info"
        )
        send_async_email(
            ticket.sender_email,
            f"Kartelog Support Ticket [{ticket.ticket_ref}] Received",
            f"Hello {ticket.sender_name},\nWe received your {ticket.ticket_type.replace('_', ' ')} submission regarding '{ticket.subject}'."
        )
        for adm in User.query.filter_by(role='admin').all():
            send_async_email(
                adm.email,
                f"[Support/Dispute {ticket.ticket_ref}] {ticket.subject}",
                f"From: {ticket.sender_name} ({ticket.sender_email})\nType: {ticket.ticket_type}\nOrder: {ticket.order_ref or 'N/A'}\nMessage: {ticket.message}"
            )
        flash(f"Submitted! Ticket Reference: {ticket.ticket_ref}. Email confirmation sent.", "success")
        return redirect(url_for('support'))

    return render_template('support.html')


# ==============================================================================
# SUPERADMIN END: FULL DETAILS OF ALL CUSTOMERS, VENDORS & RIDERS + EVENTS
# ==============================================================================

@app.route('/superadmin')
@login_required
def superadmin_panel():
    if current_user.role != 'admin':
        flash("SuperAdmin privileges required.", "danger")
        return redirect(url_for('dashboard'))

    category_filter = request.args.get('category', '')
    q = request.args.get('q', '')

    event_query = EventAuditLog.query
    if category_filter:
        event_query = event_query.filter_by(event_category=category_filter)
    if q:
        event_query = event_query.filter(
            EventAuditLog.description.ilike(f'%{q}%') | EventAuditLog.actor_name.ilike(f'%{q}%')
        )

    events = event_query.order_by(EventAuditLog.created_at.desc()).limit(300).all()
    pending_kyc = User.query.filter(User.verification_status == 'pending').all()
    all_users = User.query.order_by(User.created_at.desc()).all()
    customers_list = User.query.filter_by(role='customer').order_by(User.created_at.desc()).all()
    vendors_list = User.query.filter_by(role='vendor').order_by(User.created_at.desc()).all()
    riders_list = User.query.filter_by(role='rider').order_by(User.created_at.desc()).all()

    all_orders = OrderNegotiation.query.order_by(OrderNegotiation.created_at.desc()).all()
    all_listings = Listing.query.order_by(Listing.created_at.desc()).all()
    tickets = SupportTicket.query.order_by(SupportTicket.created_at.desc()).all()
    ads = Advertisement.query.order_by(Advertisement.created_at.desc()).all()

    verified_vendors = User.query.filter_by(role='vendor', is_verified=True).all()
    verified_riders = User.query.filter_by(role='rider', is_verified=True).all()

    total_commission = sum((o.kartelog_item_fee + o.kartelog_rider_fee) for o in all_orders if o.payment_status == 'released')
    total_ad_revenue = sum(a.amount_paid for a in ads if a.is_paid)

    return render_template(
        'superadmin.html',
        events=events,
        pending_kyc=pending_kyc,
        all_users=all_users,
        customers_list=customers_list,
        vendors_list=vendors_list,
        riders_list=riders_list,
        all_orders=all_orders,
        all_listings=all_listings,
        tickets=tickets,
        ads=ads,
        verified_vendors=verified_vendors,
        verified_riders=verified_riders,
        total_commission=total_commission,
        total_ad_revenue=total_ad_revenue,
        category_filter=category_filter,
        q=q
    )


@app.route('/superadmin/export-events.csv')
@login_required
def export_superadmin_events_csv():
    if current_user.role != 'admin':
        abort(403)
    events = EventAuditLog.query.order_by(EventAuditLog.created_at.desc()).limit(1000).all()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Category", "Severity", "Actor", "Role", "IP Address", "Description", "Timestamp UTC"])
    for ev in events:
        writer.writerow([
            ev.id, ev.event_category, ev.severity, ev.actor_name,
            ev.actor_role, ev.ip_address, ev.description,
            ev.created_at.strftime("%Y-%m-%d %H:%M:%S")
        ])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=kartelog_superadmin_events.csv"}
    )


@app.route('/superadmin/order/<int:order_id>/refund-escrow', methods=['POST'])
@login_required
def superadmin_refund_escrow(order_id):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard'))
    order = OrderNegotiation.query.get_or_404(order_id)
    order.payment_status = 'refunded'
    order.order_status = 'refunded'
    bundle_items = json.loads(order.bundle_items_json or '[]')
    if bundle_items:
        for bi in bundle_items:
            lst = Listing.query.get(bi.get('listing_id'))
            if lst and lst.listing_type == 'product':
                lst.stock_qty = (lst.stock_qty or 0) + int(bi.get('qty', 1))
                lst.is_active = True
    elif order.listing and order.listing.listing_type == 'product':
        order.listing.stock_qty = (order.listing.stock_qty or 0) + (order.quantity_requested or 1)
        order.listing.is_active = True
    db.session.commit()
    record_platform_event("ESCROW", f"SuperAdmin REFUNDED escrow of NGN {order.total_paid:,.2f} for {order.order_ref} and restored stock.", severity="critical")
    notify_order_parties(
        order,
        f"Escrow Refunded - {order.order_ref}",
        body_for_customer=f"Hello {order.customer.full_name},\nSuperAdmin refunded NGN {order.total_paid:,.2f} for order {order.order_ref}.",
        body_for_vendor=f"Hello {order.vendor.full_name},\nOrder {order.order_ref} was refunded by SuperAdmin following dispute review." if order.vendor else None,
        body_for_rider=f"Hello {order.rider.full_name},\nOrder {order.order_ref} was refunded by SuperAdmin following dispute review." if order.rider else None
    )
    flash(f"Escrow refunded for {order.order_ref}.", "info")
    return redirect(url_for('superadmin_panel'))


@app.route('/superadmin/order/<int:order_id>/force-release', methods=['POST'])
@login_required
def superadmin_force_release(order_id):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard'))
    order = OrderNegotiation.query.get_or_404(order_id)
    if order.payment_status != 'escrow_held':
        flash("Order is not currently in escrow.", "warning")
        return redirect(url_for('superadmin_panel'))

    if order.requires_dispatch and order.rider and order.rider_net_payout > 0:
        initiate_paystack_transfer(order.rider_net_payout, order.rider.paystack_recipient_code, f"SuperAdmin Release Rider 95% {order.order_ref}")
    if order.vendor and order.vendor_net_payout > 0:
        initiate_paystack_transfer(order.vendor_net_payout, order.vendor.paystack_recipient_code, f"SuperAdmin Release Vendor 95% {order.order_ref}")

    order.payment_status = 'released'
    order.order_status = 'delivered_confirmed'
    db.session.commit()
    record_platform_event("PAYOUT", f"SuperAdmin FORCE-RELEASED 95% payouts for disputed order {order.order_ref}.", severity="warning")
    notify_order_parties(
        order,
        f"Dispute Resolved & Payouts Released - {order.order_ref}",
        body_for_customer=f"Hello {order.customer.full_name},\nSuperAdmin resolved the dispute on {order.order_ref} and released escrow payouts.",
        body_for_vendor=f"Hello {order.vendor.full_name},\nDispute resolved on {order.order_ref}. Your 95% payout of NGN {order.vendor_net_payout:,.2f} has been released." if order.vendor else None,
        body_for_rider=f"Hello {order.rider.full_name},\nDispute resolved on {order.order_ref}. Your 95% payout of NGN {order.rider_net_payout:,.2f} has been released." if order.rider else None
    )
    flash(f"Disputed escrow force-released for {order.order_ref}.", "success")
    return redirect(url_for('superadmin_panel'))


@app.route('/superadmin/verify-user/<int:user_id>/<decision>', methods=['POST'])
@login_required
def superadmin_verify_user(user_id, decision):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard'))
    user = User.query.get_or_404(user_id)
    if decision == 'approve':
        user.is_verified = True
        user.verification_status = 'verified'
        record_platform_event("KYC", f"SuperAdmin APPROVED verification for {user.role.upper()} '{user.full_name}'.", severity="success")
        send_async_email(user.email, "Kartelog KYC Verified!", f"Congratulations {user.full_name}, your {user.role} account is now Verified!")
    else:
        user.is_verified = False
        user.verification_status = 'rejected'
        record_platform_event("KYC", f"SuperAdmin REJECTED verification for {user.role.upper()} '{user.full_name}'.", severity="critical")
    db.session.commit()
    flash(f"User {user.full_name} marked as {user.verification_status}.", "info")
    return redirect(url_for('superadmin_panel'))


@app.route('/superadmin/toggle-suspend/<int:user_id>', methods=['POST'])
@login_required
def superadmin_toggle_suspend(user_id):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard'))
    user = User.query.get_or_404(user_id)
    if user.role == 'admin':
        flash("Cannot suspend a SuperAdmin account.", "warning")
        return redirect(url_for('superadmin_panel'))
    user.is_suspended = not user.is_suspended
    db.session.commit()
    state_txt = "SUSPENDED" if user.is_suspended else "REACTIVATED"
    record_platform_event("MODERATION", f"SuperAdmin {state_txt} account '{user.full_name}' ({user.email}).", severity="critical" if user.is_suspended else "success")
    send_async_email(
        user.email,
        f"Kartelog Account Status Update: {state_txt}",
        f"Hello {user.full_name},\nYour Kartelog account status has been updated to {state_txt} by SuperAdmin."
    )
    flash(f"Account {user.full_name} is now {state_txt}.", "info")
    return redirect(url_for('superadmin_panel'))


@app.route('/superadmin/resolve-ticket/<int:ticket_id>', methods=['POST'])
@login_required
def superadmin_resolve_ticket(ticket_id):
    if current_user.role != 'admin':
        return redirect(url_for('dashboard'))
    ticket = SupportTicket.query.get_or_404(ticket_id)
    ticket.status = 'resolved'
    db.session.commit()
    record_platform_event("SUPPORT", f"SuperAdmin resolved support ticket {ticket.ticket_ref}.", severity="success")
    send_async_email(
        ticket.sender_email,
        f"Kartelog Support Ticket [{ticket.ticket_ref}] Resolved",
        f"Hello {ticket.sender_name},\nYour ticket '{ticket.subject}' ({ticket.ticket_ref}) has been marked as resolved by Kartelog SuperAdmin."
    )
    flash(f"Ticket {ticket.ticket_ref} marked resolved.", "success")
    return redirect(url_for('superadmin_panel'))


@app.route('/api/paystack/webhook', methods=['POST'])
def paystack_webhook():
    raw_body = request.get_data()
    signature = request.headers.get('x-paystack-signature', '')
    if PAYSTACK_SECRET_KEY and not PAYSTACK_SECRET_KEY.startswith('sk_test_your'):
        computed = hmac.new(
            PAYSTACK_SECRET_KEY.encode('utf-8'),
            raw_body,
            hashlib.sha512
        ).hexdigest()
        if not hmac.compare_digest(computed, signature):
            record_platform_event("WEBHOOK", "Rejected Paystack webhook with invalid signature.", severity="critical")
            return jsonify({"status": "invalid signature"}), 401

    payload = request.get_json(silent=True) or {}
    event_name = payload.get('event', 'unknown')
    data = payload.get('data', {})
    ref = data.get('reference') or data.get('transfer_code') or 'N/A'
    record_platform_event("WEBHOOK", f"Paystack webhook received: '{event_name}' (Ref: {ref}).", severity="info")
    return jsonify({"status": "received"}), 200


# ==============================================================================
# SOCKET.IO REAL-TIME EVENTS: SUPERADMIN MONITOR & LIVE GPS
# ==============================================================================

@socketio.on('join_superadmin_monitor')
def handle_join_superadmin():
    if current_user.is_authenticated and current_user.role == 'admin':
        join_room('superadmin_monitor')
        emit('system_msg', {'msg': 'SuperAdmin live event surveillance stream connected.'})


@socketio.on('join_order_room')
def handle_join_room(data):
    room = f"order_{data['order_id']}"
    join_room(room)
    record_platform_event("TELEMETRY", f"Joined live telemetry room for Order #{data['order_id']}.")


@socketio.on('rider_gps_update')
def handle_rider_gps(data):
    order_id = data.get('order_id')
    lat = float(data.get('lat'))
    lng = float(data.get('lng'))
    if current_user.is_authenticated and current_user.role == 'rider':
        current_user.current_lat = lat
        current_user.current_lng = lng
        db.session.commit()
        record_platform_event("GPS", f"Rider streamed live GPS ({lat:.5f}, {lng:.5f}) for Order #{order_id}.")
    emit('live_rider_location', {'order_id': order_id, 'lat': lat, 'lng': lng}, room=f"order_{order_id}")


# ==============================================================================
# SEED SUPERADMIN ONLY (NO DUMMY VENDORS, RIDERS, OR LISTINGS)
# ==============================================================================

def seed_database():
    if not User.query.filter_by(role='admin').first():
        admin = User(
            full_name="Kartelog Super Admin",
            email="admin@kartelog.com",
            phone="08000000000",
            password_hash=generate_password_hash("Admin123!"),
            role="admin",
            is_verified=True,
            verification_status="verified"
        )
        db.session.add(admin)
        db.session.commit()

        db.session.add(EventAuditLog(
            event_category="SYSTEM",
            severity="info",
            actor_name="Kartelog Core Engine",
            actor_role="system",
            ip_address="127.0.0.1",
            description="Kartelog Enterprise initialized cleanly with SuperAdmin account only."
        ))
        db.session.commit()


if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        seed_database()
    socketio.run(app, debug=True, host='0.0.0.0', port=5000, allow_unsafe_werkzeug=True)
