"""
TravelGo: Cloud-Based Travel Booking Platform
Single-file Flask backend supporting both AWS (DynamoDB + SNS + IAM) and persistent Local Demo Mode.

Security notes:
- Uses Boto3 default credential provider chain ONLY (EC2 IAM Instance Profile on AWS).
- Never hardcodes AWS access keys or secret keys.
- Uses environment variables solely for non-secret configuration (region, table names, topic ARN).
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.config import Config as BotoConfig
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError, PartialCredentialsError
from dotenv import load_dotenv
from flask import (
    Flask,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

# Load non-secret config from .env if present
load_dotenv()

# ---------------------------------------------------------------------------
# Logging & App Configuration
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("travelgo")

BASE_DIR = Path(__file__).resolve().parent
INSTANCE_DIR = BASE_DIR / "instance"
INSTANCE_DIR.mkdir(parents=True, exist_ok=True)
DEMO_DATA_PATH = INSTANCE_DIR / os.getenv("TRAVELGO_DEMO_FILE", "demo_data.json")

# Non-secret AWS Configuration
AWS_REGION = os.getenv("AWS_REGION", "ap-south-1")
TRAVELGO_MODE_CONFIG = os.getenv("TRAVELGO_MODE", "auto").strip().lower()
USERS_TABLE_NAME = os.getenv("DYNAMODB_USERS_TABLE", "TravelGo_Users")
LISTINGS_TABLE_NAME = os.getenv("DYNAMODB_LISTINGS_TABLE", "TravelGo_Listings")
BOOKINGS_TABLE_NAME = os.getenv("DYNAMODB_BOOKINGS_TABLE", "TravelGo_Bookings")
NOTIFICATIONS_TABLE_NAME = os.getenv("DYNAMODB_NOTIFICATIONS_TABLE", "TravelGo_Notifications")
SNS_TOPIC_ARN = os.getenv("SNS_TOPIC_ARN", "").strip()

VALID_TRAVEL_TYPES = ("flight", "train", "bus", "hotel")
VALID_BOOKING_STATUSES = ("CONFIRMED", "CANCELLED")
PROMO_CODES = {
    "TRAVEL10": {"type": "percent", "value": 10, "max_discount": 1500, "label": "10% off up to ₹1,500"},
    "FIRST500": {"type": "flat", "value": 500, "min_subtotal": 2000, "label": "Flat ₹500 off orders above ₹2,000"},
    "AWSCLOUD": {"type": "percent", "value": 12, "max_discount": 2000, "label": "12% cloud launch offer up to ₹2,000"},
}

app = Flask(
    __name__,
    template_folder=str(BASE_DIR / "templates"),
    static_folder=str(BASE_DIR / "static"),
)
app.config.update(
    SECRET_KEY=os.getenv("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "0") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
)


# ---------------------------------------------------------------------------
# Helpers: Dates, DynamoDB Decimal Conversion, Validation
# ---------------------------------------------------------------------------
def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def default_future_date(days_ahead: int = 7) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days_ahead)).strftime("%Y-%m-%d")


def to_dynamo(value: Any) -> Any:
    """Recursively convert floats to Decimal for DynamoDB compatibility."""
    if isinstance(value, float):
        return Decimal(str(round(value, 2)))
    if isinstance(value, dict):
        return {k: to_dynamo(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [to_dynamo(v) for v in value]
    return value


def from_dynamo(value: Any) -> Any:
    """Recursively convert DynamoDB Decimal values back to int/float for JSON."""
    if isinstance(value, Decimal):
        if value % 1 == 0:
            return int(value)
        return float(value)
    if isinstance(value, dict):
        return {k: from_dynamo(v) for k, v in value.items()}
    if isinstance(value, list):
        return [from_dynamo(v) for v in value]
    return value


def generate_pnr(travel_type: str) -> str:
    prefix = {"flight": "TGFL", "train": "TGTR", "bus": "TGBS", "hotel": "TGHT"}.get(travel_type, "TG")
    return f"{prefix}{secrets.token_hex(3).upper()}"


def is_valid_email(email: str) -> bool:
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email or ""))


def sanitize_user(user: Dict[str, Any]) -> Dict[str, Any]:
    """Strip password hash before returning user data to API callers."""
    return {
        "user_id": user["user_id"],
        "full_name": user["full_name"],
        "email": user["email"],
        "phone": user.get("phone", ""),
        "role": user.get("role", "traveller"),
        "sns_email_alerts": bool(user.get("sns_email_alerts", True)),
        "sns_sms_alerts": bool(user.get("sns_sms_alerts", False)),
        "home_city": user.get("home_city", ""),
        "created_at": user.get("created_at", ""),
    }


def calculate_fare(
    unit_price: float,
    quantity: int,
    travel_type: str,
    nights: int = 1,
    promo_code: str = "",
) -> Dict[str, Any]:
    """Server-side fare, tax, and promo computation."""
    multiplier = quantity * (nights if travel_type == "hotel" else 1)
    subtotal = round(float(unit_price) * multiplier, 2)

    discount = 0.0
    applied_promo = None
    code = (promo_code or "").strip().upper()
    if code and code in PROMO_CODES:
        promo = PROMO_CODES[code]
        min_sub = promo.get("min_subtotal", 0)
        if subtotal >= min_sub:
            if promo["type"] == "percent":
                raw = subtotal * (promo["value"] / 100.0)
                discount = round(min(raw, promo.get("max_discount", raw)), 2)
            else:
                discount = round(float(promo["value"]), 2)
            applied_promo = {"code": code, "label": promo["label"], "discount": discount}

    taxable = max(0.0, subtotal - discount)
    tax_rate = 0.12 if travel_type == "hotel" else 0.05
    taxes = round(taxable * tax_rate, 2)
    convenience_fee = 0.0 if travel_type == "hotel" else 149.0
    total = round(taxable + taxes + convenience_fee, 2)

    return {
        "unit_price": round(float(unit_price), 2),
        "quantity": quantity,
        "nights": nights if travel_type == "hotel" else 1,
        "subtotal": subtotal,
        "discount": discount,
        "promo": applied_promo,
        "tax_rate_percent": int(tax_rate * 100),
        "taxes": taxes,
        "convenience_fee": convenience_fee,
        "total_amount": total,
        "currency": "INR",
    }


def calculate_refund(booking: Dict[str, Any]) -> Dict[str, Any]:
    """Compute cancellation fee & refund based on time until travel date."""
    total_paid = float(booking.get("total_amount", 0))
    travel_date_str = booking.get("travel_date", "")
    refund_pct = 0.85
    policy_label = "Standard cancellation (85% refundable)"

    try:
        travel_dt = datetime.strptime(travel_date_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        hours_left = (travel_dt - datetime.now(timezone.utc)).total_seconds() / 3600
        if hours_left >= 72:
            refund_pct = 0.90
            policy_label = "Free flex window (>72h prior): 90% refundable"
        elif hours_left >= 24:
            refund_pct = 0.75
            policy_label = "Mid-window (24–72h prior): 75% refundable"
        elif hours_left > 0:
            refund_pct = 0.50
            policy_label = "Last-minute (<24h prior): 50% refundable"
        else:
            refund_pct = 0.0
            policy_label = "Past departure/check-in date: non-refundable"
    except ValueError:
        pass

    refund_amount = round(total_paid * refund_pct, 2)
    cancellation_fee = round(total_paid - refund_amount, 2)
    return {
        "refund_percent": int(refund_pct * 100),
        "refund_amount": refund_amount,
        "cancellation_fee": cancellation_fee,
        "policy_label": policy_label,
    }


# ---------------------------------------------------------------------------
# Seed Data Factory (Domain-Specific: TravelGo Flights, Trains, Buses, Hotels)
# ---------------------------------------------------------------------------
def build_seed_data() -> Dict[str, Any]:
    now = utc_now_iso()
    traveller_id = "usr-demo-arjun"
    admin_id = "usr-demo-admin"

    users = [
        {
            "user_id": traveller_id,
            "full_name": "Arjun Mehta",
            "email": "arjun@travelgo.demo",
            "phone": "+91 98201 44510",
            "role": "traveller",
            "password_hash": generate_password_hash("Travel@123"),
            "sns_email_alerts": True,
            "sns_sms_alerts": True,
            "home_city": "Mumbai",
            "created_at": now,
        },
        {
            "user_id": admin_id,
            "full_name": "Priya Nair",
            "email": "admin@travelgo.demo",
            "phone": "+91 98450 77821",
            "role": "admin",
            "password_hash": generate_password_hash("Admin@123"),
            "sns_email_alerts": True,
            "sns_sms_alerts": False,
            "home_city": "Bengaluru",
            "created_at": now,
        },
    ]

    listings = [
        # --- FLIGHTS ---
        {
            "listing_id": "flt-bom-goi-01",
            "travel_type": "flight",
            "title": "IndiGo 6E-5342 Coastal Hopper",
            "operator": "IndiGo Airlines",
            "code": "6E-5342",
            "origin": "Mumbai",
            "origin_code": "BOM",
            "destination": "Goa",
            "destination_code": "GOI",
            "departure_time": "08:15",
            "arrival_time": "09:30",
            "duration": "1h 15m",
            "cabin_or_class": "Economy Flex",
            "stops": "Non-stop",
            "price": 4250,
            "available_units": 38,
            "total_units": 180,
            "rating": 4.6,
            "reviews_count": 412,
            "image": "/static/images/hero_travel.jpg",
            "featured": True,
            "badge": "Best Seller",
            "amenities": ["15 kg Check-in", "7 kg Cabin", "Free Date Change", "Web Check-in"],
            "description": "Fast morning non-stop hop from Mumbai Terminal 2 to Goa Dabolim Airport with generous baggage allowance and punctual arrivals.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "flt-del-jai-02",
            "travel_type": "flight",
            "title": "Air India AI-491 Royal Express",
            "operator": "Air India",
            "code": "AI-491",
            "origin": "Delhi",
            "origin_code": "DEL",
            "destination": "Jaipur",
            "destination_code": "JAI",
            "departure_time": "10:40",
            "arrival_time": "11:45",
            "duration": "1h 05m",
            "cabin_or_class": "Economy Classic",
            "stops": "Non-stop",
            "price": 3480,
            "available_units": 24,
            "total_units": 150,
            "rating": 4.4,
            "reviews_count": 289,
            "image": "/static/images/dest_jaipur.jpg",
            "featured": False,
            "badge": "Quick Hop",
            "amenities": ["Hot Refreshment", "20 kg Check-in", "USB Charging", "Priority Boarding"],
            "description": "Convenient mid-morning link between Indira Gandhi International Airport and the Pink City, including complimentary refreshments.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "flt-blr-cok-03",
            "travel_type": "flight",
            "title": "Akasa Air QP-1128 Malabar Breeze",
            "operator": "Akasa Air",
            "code": "QP-1128",
            "origin": "Bengaluru",
            "origin_code": "BLR",
            "destination": "Kochi",
            "destination_code": "COK",
            "departure_time": "14:20",
            "arrival_time": "15:35",
            "duration": "1h 15m",
            "cabin_or_class": "Economy Saver",
            "stops": "Non-stop",
            "price": 3890,
            "available_units": 19,
            "total_units": 186,
            "rating": 4.7,
            "reviews_count": 345,
            "image": "/static/images/dest_kerala.jpg",
            "featured": True,
            "badge": "Top Rated",
            "amenities": ["Extra Legroom", "USB-C Ports", "15 kg Check-in", "Café Onboard"],
            "description": "Smooth afternoon Boeing 737 MAX flight into Kerala's coastal gateway with modern leather seats and rapid boarding.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "flt-del-bom-04",
            "travel_type": "flight",
            "title": "Vistara UK-951 Business Select",
            "operator": "Air India (Vistara)",
            "code": "UK-951",
            "origin": "Delhi",
            "origin_code": "DEL",
            "destination": "Mumbai",
            "destination_code": "BOM",
            "departure_time": "18:00",
            "arrival_time": "20:15",
            "duration": "2h 15m",
            "cabin_or_class": "Premium Economy",
            "stops": "Non-stop",
            "price": 7650,
            "available_units": 14,
            "total_units": 32,
            "rating": 4.8,
            "reviews_count": 620,
            "image": "/static/images/hero_travel.jpg",
            "featured": False,
            "badge": "Premium",
            "amenities": ["Gourmet Meal", "25 kg Check-in", "Dedicated Check-in", "Lounge Access"],
            "description": "Signature flagship corridor flight connecting Delhi and Mumbai in elevated comfort with curated hot dining.",
            "active": True,
            "created_at": now,
        },
        # --- TRAINS ---
        {
            "listing_id": "trn-bom-goi-01",
            "travel_type": "train",
            "title": "Vande Bharat Express 22229",
            "operator": "Indian Railways",
            "code": "22229",
            "origin": "Mumbai",
            "origin_code": "CSMT",
            "destination": "Goa",
            "destination_code": "MAO",
            "departure_time": "05:25",
            "arrival_time": "13:10",
            "duration": "7h 45m",
            "cabin_or_class": "AC Chair Car (CC)",
            "stops": "6 Stops",
            "price": 1970,
            "available_units": 54,
            "total_units": 220,
            "rating": 4.9,
            "reviews_count": 890,
            "image": "/static/images/mode_train.jpg",
            "featured": True,
            "badge": "Scenic Route",
            "amenities": ["Konkan Coast Views", "Breakfast & Lunch", "Reclining Seats", "Power Sockets"],
            "description": "High-speed panoramic rail journey hugging the lush Western Ghats and Konkan tunnels straight to Madgaon, Goa.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "trn-del-jai-02",
            "travel_type": "train",
            "title": "Ajmer Shatabdi Express 12015",
            "operator": "Indian Railways",
            "code": "12015",
            "origin": "Delhi",
            "origin_code": "NDLS",
            "destination": "Jaipur",
            "destination_code": "JP",
            "departure_time": "06:10",
            "arrival_time": "10:40",
            "duration": "4h 30m",
            "cabin_or_class": "Executive Chair (EC)",
            "stops": "4 Stops",
            "price": 1480,
            "available_units": 31,
            "total_units": 120,
            "rating": 4.5,
            "reviews_count": 512,
            "image": "/static/images/mode_train.jpg",
            "featured": False,
            "badge": "On-Time Leader",
            "amenities": ["Complimentary Meals", "Wide AC Cabin", "Reading Light", "Bottled Water"],
            "description": "Morning express train favored by weekend explorers and business travellers heading straight into Jaipur Junction.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "trn-blr-chn-03",
            "travel_type": "train",
            "title": "Vande Bharat 20608 Tech Corridor",
            "operator": "Indian Railways",
            "code": "20608",
            "origin": "Bengaluru",
            "origin_code": "SBC",
            "destination": "Chennai",
            "destination_code": "MAS",
            "departure_time": "17:00",
            "arrival_time": "21:20",
            "duration": "4h 20m",
            "cabin_or_class": "AC Chair Car (CC)",
            "stops": "2 Stops",
            "price": 1150,
            "available_units": 62,
            "total_units": 240,
            "rating": 4.8,
            "reviews_count": 730,
            "image": "/static/images/mode_train.jpg",
            "featured": False,
            "badge": "Eco Choice",
            "amenities": ["Evening Snacks", "Bio-Vacuum Toilets", "Infotainment", "Wi-Fi Ready"],
            "description": "Silent, rapid evening rail connection linking Bengaluru and Chennai with minimal stops and executive comfort.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "trn-bom-del-04",
            "travel_type": "train",
            "title": "Mumbai Rajdhani Express 12951",
            "operator": "Indian Railways",
            "code": "12951",
            "origin": "Mumbai",
            "origin_code": "MMCT",
            "destination": "Delhi",
            "destination_code": "NDLS",
            "departure_time": "17:00",
            "arrival_time": "08:32",
            "duration": "15h 32m",
            "cabin_or_class": "AC 2-Tier (2A)",
            "stops": "7 Stops",
            "price": 3240,
            "available_units": 22,
            "total_units": 96,
            "rating": 4.7,
            "reviews_count": 980,
            "image": "/static/images/mode_train.jpg",
            "featured": False,
            "badge": "Overnight Classic",
            "amenities": ["Crisp Linen Set", "Dinner & Breakfast", "Privacy Curtains", "Charging Point"],
            "description": "India's iconic overnight superfast sleeper service whisking you comfortably from Mumbai Central to New Delhi by dawn.",
            "active": True,
            "created_at": now,
        },
        # --- BUSES ---
        {
            "listing_id": "bus-bom-goi-01",
            "travel_type": "bus",
            "title": "Coastal Cruiser Volvo B11R Sleeper",
            "operator": "Konkan Luxe Coaches",
            "code": "KL-402",
            "origin": "Mumbai",
            "origin_code": "Dadar",
            "destination": "Goa",
            "destination_code": "Panjim",
            "departure_time": "20:30",
            "arrival_time": "08:15",
            "duration": "11h 45m",
            "cabin_or_class": "AC Multi-Axle Sleeper",
            "stops": "3 Pickups",
            "price": 1350,
            "available_units": 18,
            "total_units": 36,
            "rating": 4.6,
            "reviews_count": 264,
            "image": "/static/images/mode_bus.jpg",
            "featured": True,
            "badge": "Live Tracking",
            "amenities": ["Fresh Blanket", "Individual AC Vent", "USB Fast Charge", "GPS Live Link"],
            "description": "Overnight luxury Volvo sleeper coach with plush lower & upper berths, clean rest stops, and real-time boarding alerts.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "bus-del-jai-02",
            "travel_type": "bus",
            "title": "Pink City Scania Executive Express",
            "operator": "NeuGo Electric & Luxe",
            "code": "NG-108",
            "origin": "Delhi",
            "origin_code": "Kashmiri Gate",
            "destination": "Jaipur",
            "destination_code": "Sindhi Camp",
            "departure_time": "07:00",
            "arrival_time": "12:15",
            "duration": "5h 15m",
            "cabin_or_class": "AC Semi-Sleeper",
            "stops": "2 Pickups",
            "price": 780,
            "available_units": 28,
            "total_units": 45,
            "rating": 4.5,
            "reviews_count": 410,
            "image": "/static/images/mode_bus.jpg",
            "featured": False,
            "badge": "Zero Emission",
            "amenities": ["Onboard Lounge Stop", "Reclining Seats", "Water Bottle", "High-Speed Wi-Fi"],
            "description": "Quiet electric intercity coach cruising the Delhi–Jaipur Expressway with curated midway refreshment lounges.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "bus-blr-cok-03",
            "travel_type": "bus",
            "title": "Malabar Star Benz Glider Sleeper",
            "operator": "IntrCity SmartBus",
            "code": "IC-719",
            "origin": "Bengaluru",
            "origin_code": "Silk Board",
            "destination": "Kochi",
            "destination_code": "Vyttila Hub",
            "departure_time": "21:15",
            "arrival_time": "06:45",
            "duration": "9h 30m",
            "cabin_or_class": "AC Sleeper (2+1)",
            "stops": "4 Pickups",
            "price": 1190,
            "available_units": 15,
            "total_units": 32,
            "rating": 4.4,
            "reviews_count": 195,
            "image": "/static/images/mode_bus.jpg",
            "featured": False,
            "badge": "SmartBus",
            "amenities": ["Washroom Onboard", "Luggage Tagging", "Snacks Kit", "CCTV Security"],
            "description": "Comfortable overnight sleeper equipped with onboard washroom and captain-assisted boarding across South Bengaluru.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "bus-bom-pun-04",
            "travel_type": "bus",
            "title": "Sahyadri Vista Expressway Coach",
            "operator": "Shivneri Luxe",
            "code": "SH-214",
            "origin": "Mumbai",
            "origin_code": "Bandra",
            "destination": "Pune",
            "destination_code": "Hinjewadi",
            "departure_time": "09:00",
            "arrival_time": "12:10",
            "duration": "3h 10m",
            "cabin_or_class": "AC Seater",
            "stops": "2 Pickups",
            "price": 540,
            "available_units": 30,
            "total_units": 48,
            "rating": 4.3,
            "reviews_count": 320,
            "image": "/static/images/mode_bus.jpg",
            "featured": False,
            "badge": "Value Pick",
            "amenities": ["Expressway Direct", "Pushback Seats", "Charging Ports", "Punctual Guarantee"],
            "description": "Frequent expressway shuttle linking Mumbai's suburbs straight to Pune's IT hub without city detours.",
            "active": True,
            "created_at": now,
        },
        # --- HOTELS ---
        {
            "listing_id": "htl-goi-01",
            "travel_type": "hotel",
            "title": "Casa Palolem Coastal Sanctuary",
            "operator": "TravelGo Boutique Collection",
            "code": "HTL-GOI-01",
            "origin": "Goa",
            "origin_code": "South Goa",
            "destination": "Goa",
            "destination_code": "Palolem Beach",
            "departure_time": "14:00 Check-in",
            "arrival_time": "11:00 Check-out",
            "duration": "Per night",
            "cabin_or_class": "Ocean Balcony Suite",
            "stops": "Beachfront",
            "price": 6800,
            "available_units": 9,
            "total_units": 24,
            "rating": 4.9,
            "reviews_count": 538,
            "image": "/static/images/dest_goa.jpg",
            "featured": True,
            "badge": "Editorial Pick",
            "amenities": ["Private Beach", "Artisan Breakfast", "Infinity Pool", "Airport Transfer"],
            "description": "Sun-drenched timber and lime-plaster sanctuary tucked beside quiet Palolem palms, steps from calm emerald tides.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "htl-jai-02",
            "travel_type": "hotel",
            "title": "Haveli Surya Courtyard Palace",
            "operator": "Rajputana Heritage Stays",
            "code": "HTL-JAI-02",
            "origin": "Jaipur",
            "origin_code": "Old City",
            "destination": "Jaipur",
            "destination_code": "Bani Park",
            "departure_time": "13:00 Check-in",
            "arrival_time": "11:00 Check-out",
            "duration": "Per night",
            "cabin_or_class": "Heritage Courtyard Room",
            "stops": "City Center",
            "price": 5400,
            "available_units": 12,
            "total_units": 28,
            "rating": 4.8,
            "reviews_count": 442,
            "image": "/static/images/dest_jaipur.jpg",
            "featured": True,
            "badge": "Heritage Gem",
            "amenities": ["Reflecting Pool", "Rooftop Dining", "Complimentary High-Tea", "Guided Walk"],
            "description": "Restored 19th-century sandstone haveli featuring serene arched colonnades, courtyard lanterns, and Rajasthani hospitality.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "htl-ker-03",
            "travel_type": "hotel",
            "title": "Vembanad Mist Backwater Retreat",
            "operator": "Malabar Living",
            "code": "HTL-KER-03",
            "origin": "Kochi",
            "origin_code": "Alleppey",
            "destination": "Kochi",
            "destination_code": "Kumarakom",
            "departure_time": "14:00 Check-in",
            "arrival_time": "11:00 Check-out",
            "duration": "Per night",
            "cabin_or_class": "Lagoon Veranda Villa",
            "stops": "Waterfront",
            "price": 7200,
            "available_units": 7,
            "total_units": 18,
            "rating": 4.9,
            "reviews_count": 318,
            "image": "/static/images/dest_kerala.jpg",
            "featured": True,
            "badge": "Calm Escape",
            "amenities": ["Sunset Boat Cruise", "Ayurvedic Spa", "Farm-to-Table Meals", "Private Deck"],
            "description": "Wake to misty palm reflections and gliding wooden ketuvallams from your teakwood veranda along the quiet lagoon.",
            "active": True,
            "created_at": now,
        },
        {
            "listing_id": "htl-blr-04",
            "travel_type": "hotel",
            "title": "The Veranda Hills Boutique Hotel",
            "operator": "TravelGo Boutique Collection",
            "code": "HTL-BLR-04",
            "origin": "Bengaluru",
            "origin_code": "Indiranagar",
            "destination": "Bengaluru",
            "destination_code": "Indiranagar",
            "departure_time": "14:00 Check-in",
            "arrival_time": "12:00 Check-out",
            "duration": "Per night",
            "cabin_or_class": "Teak Canopy Deluxe",
            "stops": "Central",
            "price": 4950,
            "available_units": 16,
            "total_units": 35,
            "rating": 4.7,
            "reviews_count": 274,
            "image": "/static/images/mode_hotel.jpg",
            "featured": False,
            "badge": "Work & Rest",
            "amenities": ["Fiber Wi-Fi", "Specialty Coffee Bar", "Late Check-out", "Quiet Work Desk"],
            "description": "Airy architectural boutique stay with sunlit cane interiors, organic cotton linens, and leafy balcony views.",
            "active": True,
            "created_at": now,
        },
    ]

    sample_date_1 = default_future_date(9)
    sample_date_2 = default_future_date(10)
    fare_1 = calculate_fare(4250, 1, "flight")
    fare_2 = calculate_fare(6800, 1, "hotel", nights=2)

    bookings = [
        {
            "user_id": traveller_id,
            "booking_id": "bk-demo-1001",
            "pnr": "TGFL8A2C4D",
            "listing_id": "flt-bom-goi-01",
            "travel_type": "flight",
            "title": "IndiGo 6E-5342 Coastal Hopper",
            "operator": "IndiGo Airlines",
            "origin": "Mumbai",
            "destination": "Goa",
            "departure_time": "08:15",
            "arrival_time": "09:30",
            "cabin_or_class": "Economy Flex",
            "travel_date": sample_date_1,
            "check_out_date": "",
            "nights": 1,
            "guests": 1,
            "lead_passenger": "Arjun Mehta",
            "contact_email": "arjun@travelgo.demo",
            "contact_phone": "+91 98201 44510",
            "special_requests": "Window seat preferred",
            "fare_breakdown": fare_1,
            "total_amount": fare_1["total_amount"],
            "currency": "INR",
            "status": "CONFIRMED",
            "refund_info": None,
            "created_at": now,
            "updated_at": now,
        },
        {
            "user_id": traveller_id,
            "booking_id": "bk-demo-1002",
            "pnr": "TGHT4E9B11",
            "listing_id": "htl-goi-01",
            "travel_type": "hotel",
            "title": "Casa Palolem Coastal Sanctuary",
            "operator": "TravelGo Boutique Collection",
            "origin": "Goa",
            "destination": "Goa",
            "departure_time": "14:00 Check-in",
            "arrival_time": "11:00 Check-out",
            "cabin_or_class": "Ocean Balcony Suite",
            "travel_date": sample_date_2,
            "check_out_date": default_future_date(12),
            "nights": 2,
            "guests": 1,
            "lead_passenger": "Arjun Mehta",
            "contact_email": "arjun@travelgo.demo",
            "contact_phone": "+91 98201 44510",
            "special_requests": "Early arrival if possible",
            "fare_breakdown": fare_2,
            "total_amount": fare_2["total_amount"],
            "currency": "INR",
            "status": "CONFIRMED",
            "refund_info": None,
            "created_at": now,
            "updated_at": now,
        },
    ]

    notifications = [
        {
            "user_id": traveller_id,
            "notification_id": "ntf-demo-1001",
            "event_type": "BOOKING_CONFIRMED",
            "subject": "TravelGo Confirmation • PNR TGFL8A2C4D (Mumbai → Goa)",
            "message": f"Hi Arjun Mehta, your flight booking IndiGo 6E-5342 on {sample_date_1} is CONFIRMED. Total paid: ₹{fare_1['total_amount']:,.2f}. Safe travels!",
            "recipient": "arjun@travelgo.demo",
            "channel": "SNS Email (Simulated)",
            "delivery_status": "SIMULATED",
            "sns_message_id": "sim-msg-8a2c4d01",
            "related_booking_id": "bk-demo-1001",
            "created_at": now,
        },
        {
            "user_id": traveller_id,
            "notification_id": "ntf-demo-1002",
            "event_type": "BOOKING_CONFIRMED",
            "subject": "TravelGo Stay Confirmed • PNR TGHT4E9B11 (Casa Palolem)",
            "message": f"Hi Arjun Mehta, your 2-night stay at Casa Palolem Coastal Sanctuary starting {sample_date_2} is CONFIRMED. Total paid: ₹{fare_2['total_amount']:,.2f}.",
            "recipient": "arjun@travelgo.demo",
            "channel": "SNS Email (Simulated)",
            "delivery_status": "SIMULATED",
            "sns_message_id": "sim-msg-4e9b1102",
            "related_booking_id": "bk-demo-1002",
            "created_at": now,
        },
    ]

    return {
        "meta": {"seeded_at": now, "version": "1.0.0"},
        "users": users,
        "listings": listings,
        "bookings": bookings,
        "notifications": notifications,
    }


# ---------------------------------------------------------------------------
# Storage Abstraction: Persistent Local Demo JSON Store
# ---------------------------------------------------------------------------
class LocalDemoStore:
    """Thread-safe persistent JSON datastore stored in instance/demo_data.json."""

    mode = "demo"

    def __init__(self, file_path: Path):
        self.file_path = file_path
        self._lock = threading.RLock()
        self._ensure_initialized()

    def _ensure_initialized(self) -> None:
        with self._lock:
            if not self.file_path.exists():
                self.file_path.parent.mkdir(parents=True, exist_ok=True)
                self._write(build_seed_data())
                logger.info("Initialized local demo database at %s", self.file_path)
            else:
                try:
                    data = self._read()
                    for key in ("users", "listings", "bookings", "notifications"):
                        if key not in data:
                            raise ValueError(f"Missing key {key}")
                except Exception as exc:
                    logger.warning("Demo store corrupted (%s); re-seeding fresh dataset.", exc)
                    self._write(build_seed_data())

    def _read(self) -> Dict[str, Any]:
        with self._lock:
            with open(self.file_path, "r", encoding="utf-8") as f:
                return json.load(f)

    def _write(self, data: Dict[str, Any]) -> None:
        with self._lock:
            tmp = self.file_path.with_suffix(".json.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            tmp.replace(self.file_path)

    # Users
    def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        target = (email or "").strip().lower()
        for u in self._read()["users"]:
            if u["email"].lower() == target:
                return dict(u)
        return None

    def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        for u in self._read()["users"]:
            if u["user_id"] == user_id:
                return dict(u)
        return None

    def create_user(self, user: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            data = self._read()
            data["users"].append(dict(user))
            self._write(data)
            return dict(user)

    def update_user(self, user_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._lock:
            data = self._read()
            for u in data["users"]:
                if u["user_id"] == user_id:
                    u.update(updates)
                    self._write(data)
                    return dict(u)
            return None

    # Listings
    def list_listings(self, include_inactive: bool = False) -> List[Dict[str, Any]]:
        items = self._read()["listings"]
        if include_inactive:
            return [dict(x) for x in items]
        return [dict(x) for x in items if x.get("active", True)]

    def get_listing(self, listing_id: str) -> Optional[Dict[str, Any]]:
        for x in self._read()["listings"]:
            if x["listing_id"] == listing_id:
                return dict(x)
        return None

    def create_listing(self, listing: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            data = self._read()
            data["listings"].insert(0, dict(listing))
            self._write(data)
            return dict(listing)

    def update_listing(self, listing_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._lock:
            data = self._read()
            for x in data["listings"]:
                if x["listing_id"] == listing_id:
                    x.update(updates)
                    self._write(data)
                    return dict(x)
            return None

    def delete_listing(self, listing_id: str) -> bool:
        with self._lock:
            data = self._read()
            before = len(data["listings"])
            data["listings"] = [x for x in data["listings"] if x["listing_id"] != listing_id]
            if len(data["listings"]) < before:
                self._write(data)
                return True
            return False

    def adjust_listing_availability(self, listing_id: str, delta: int) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """Atomically decrement (negative delta) or restore (positive delta) units."""
        with self._lock:
            data = self._read()
            for x in data["listings"]:
                if x["listing_id"] == listing_id:
                    current = int(x.get("available_units", 0))
                    new_val = current + delta
                    if new_val < 0:
                        return False, dict(x)
                    max_units = int(x.get("total_units", max(current, new_val)))
                    x["available_units"] = min(new_val, max_units)
                    self._write(data)
                    return True, dict(x)
            return False, None

    # Bookings
    def create_booking(self, booking: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            data = self._read()
            data["bookings"].insert(0, dict(booking))
            self._write(data)
            return dict(booking)

    def list_bookings_by_user(self, user_id: str) -> List[Dict[str, Any]]:
        items = [dict(b) for b in self._read()["bookings"] if b["user_id"] == user_id]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items

    def list_all_bookings(self) -> List[Dict[str, Any]]:
        items = [dict(b) for b in self._read()["bookings"]]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items

    def get_booking(self, user_id: str, booking_id: str) -> Optional[Dict[str, Any]]:
        for b in self._read()["bookings"]:
            if b["user_id"] == user_id and b["booking_id"] == booking_id:
                return dict(b)
        return None

    def get_booking_any_user(self, booking_id: str) -> Optional[Dict[str, Any]]:
        for b in self._read()["bookings"]:
            if b["booking_id"] == booking_id:
                return dict(b)
        return None

    def update_booking(self, user_id: str, booking_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self._lock:
            data = self._read()
            for b in data["bookings"]:
                if b["user_id"] == user_id and b["booking_id"] == booking_id:
                    b.update(updates)
                    self._write(data)
                    return dict(b)
            return None

    # Notifications
    def save_notification(self, notification: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            data = self._read()
            data["notifications"].insert(0, dict(notification))
            self._write(data)
            return dict(notification)

    def list_notifications_by_user(self, user_id: str) -> List[Dict[str, Any]]:
        items = [dict(n) for n in self._read()["notifications"] if n["user_id"] == user_id]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items

    def list_all_notifications(self) -> List[Dict[str, Any]]:
        items = [dict(n) for n in self._read()["notifications"]]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items


# ---------------------------------------------------------------------------
# Storage Abstraction: Amazon DynamoDB via Boto3 Default Credential Chain
# ---------------------------------------------------------------------------
class DynamoDBStore:
    """AWS DynamoDB storage backend using IAM Role / default Boto3 credentials."""

    mode = "aws"

    def __init__(self, region: str):
        cfg = BotoConfig(region_name=region, connect_timeout=4, read_timeout=6, retries={"max_attempts": 2})
        self.session = boto3.Session(region_name=region)
        self.dynamodb = self.session.resource("dynamodb", config=cfg)
        self.users_table = self.dynamodb.Table(USERS_TABLE_NAME)
        self.listings_table = self.dynamodb.Table(LISTINGS_TABLE_NAME)
        self.bookings_table = self.dynamodb.Table(BOOKINGS_TABLE_NAME)
        self.notifications_table = self.dynamodb.Table(NOTIFICATIONS_TABLE_NAME)
        self._verify_tables_and_seed()

    def _verify_tables_and_seed(self) -> None:
        # Touch each table status to confirm IAM permissions & existence
        for tbl in (self.users_table, self.listings_table, self.bookings_table, self.notifications_table):
            _ = tbl.table_status

        # Seed initial catalog if listings table is empty
        resp = self.listings_table.scan(Limit=1)
        if not resp.get("Items"):
            seed = build_seed_data()
            logger.info("DynamoDB listings table empty — seeding TravelGo catalog...")
            with self.listings_table.batch_writer() as batch:
                for item in seed["listings"]:
                    batch.put_item(Item=to_dynamo(item))
            for user in seed["users"]:
                if not self.get_user_by_email(user["email"]):
                    self.users_table.put_item(Item=to_dynamo(user))

    # Users
    def get_user_by_email(self, email: str) -> Optional[Dict[str, Any]]:
        target = (email or "").strip().lower()
        try:
            resp = self.users_table.query(
                IndexName="email-index",
                KeyConditionExpression=Key("email").eq(target),
                Limit=1,
            )
            items = resp.get("Items", [])
            return from_dynamo(items[0]) if items else None
        except ClientError:
            resp = self.users_table.scan(FilterExpression=Attr("email").eq(target), Limit=5)
            items = resp.get("Items", [])
            return from_dynamo(items[0]) if items else None

    def get_user_by_id(self, user_id: str) -> Optional[Dict[str, Any]]:
        resp = self.users_table.get_item(Key={"user_id": user_id})
        item = resp.get("Item")
        return from_dynamo(item) if item else None

    def create_user(self, user: Dict[str, Any]) -> Dict[str, Any]:
        self.users_table.put_item(Item=to_dynamo(user))
        return dict(user)

    def update_user(self, user_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not updates:
            return self.get_user_by_id(user_id)
        expr_parts = []
        expr_names = {}
        expr_values = {}
        for idx, (k, v) in enumerate(updates.items()):
            nk, vk = f"#k{idx}", f":v{idx}"
            expr_parts.append(f"{nk} = {vk}")
            expr_names[nk] = k
            expr_values[vk] = to_dynamo(v)
        resp = self.users_table.update_item(
            Key={"user_id": user_id},
            UpdateExpression="SET " + ", ".join(expr_parts),
            ExpressionAttributeNames=expr_names,
            ExpressionAttributeValues=expr_values,
            ReturnValues="ALL_NEW",
        )
        return from_dynamo(resp.get("Attributes"))

    # Listings
    def list_listings(self, include_inactive: bool = False) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        resp = self.listings_table.scan()
        items.extend(resp.get("Items", []))
        while "LastEvaluatedKey" in resp:
            resp = self.listings_table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
            items.extend(resp.get("Items", []))
        parsed = [from_dynamo(x) for x in items]
        if include_inactive:
            return parsed
        return [x for x in parsed if x.get("active", True)]

    def get_listing(self, listing_id: str) -> Optional[Dict[str, Any]]:
        resp = self.listings_table.get_item(Key={"listing_id": listing_id})
        item = resp.get("Item")
        return from_dynamo(item) if item else None

    def create_listing(self, listing: Dict[str, Any]) -> Dict[str, Any]:
        self.listings_table.put_item(Item=to_dynamo(listing))
        return dict(listing)

    def update_listing(self, listing_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not updates:
            return self.get_listing(listing_id)
        expr_parts, expr_names, expr_values = [], {}, {}
        for idx, (k, v) in enumerate(updates.items()):
            nk, vk = f"#k{idx}", f":v{idx}"
            expr_parts.append(f"{nk} = {vk}")
            expr_names[nk] = k
            expr_values[vk] = to_dynamo(v)
        resp = self.listings_table.update_item(
            Key={"listing_id": listing_id},
            UpdateExpression="SET " + ", ".join(expr_parts),
            ExpressionAttributeNames=expr_names,
            ExpressionAttributeValues=expr_values,
            ReturnValues="ALL_NEW",
        )
        return from_dynamo(resp.get("Attributes"))

    def delete_listing(self, listing_id: str) -> bool:
        self.listings_table.delete_item(Key={"listing_id": listing_id})
        return True

    def adjust_listing_availability(self, listing_id: str, delta: int) -> Tuple[bool, Optional[Dict[str, Any]]]:
        try:
            if delta < 0:
                needed = abs(delta)
                resp = self.listings_table.update_item(
                    Key={"listing_id": listing_id},
                    UpdateExpression="SET available_units = available_units - :n",
                    ConditionExpression="available_units >= :n",
                    ExpressionAttributeValues={":n": Decimal(needed)},
                    ReturnValues="ALL_NEW",
                )
            else:
                resp = self.listings_table.update_item(
                    Key={"listing_id": listing_id},
                    UpdateExpression="SET available_units = available_units + :n",
                    ExpressionAttributeValues={":n": Decimal(delta)},
                    ReturnValues="ALL_NEW",
                )
            return True, from_dynamo(resp.get("Attributes"))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False, self.get_listing(listing_id)
            raise

    # Bookings
    def create_booking(self, booking: Dict[str, Any]) -> Dict[str, Any]:
        self.bookings_table.put_item(Item=to_dynamo(booking))
        return dict(booking)

    def list_bookings_by_user(self, user_id: str) -> List[Dict[str, Any]]:
        resp = self.bookings_table.query(KeyConditionExpression=Key("user_id").eq(user_id))
        items = [from_dynamo(b) for b in resp.get("Items", [])]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items

    def list_all_bookings(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        resp = self.bookings_table.scan()
        items.extend(resp.get("Items", []))
        while "LastEvaluatedKey" in resp:
            resp = self.bookings_table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
            items.extend(resp.get("Items", []))
        parsed = [from_dynamo(b) for b in items]
        parsed.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return parsed

    def get_booking(self, user_id: str, booking_id: str) -> Optional[Dict[str, Any]]:
        resp = self.bookings_table.get_item(Key={"user_id": user_id, "booking_id": booking_id})
        item = resp.get("Item")
        return from_dynamo(item) if item else None

    def get_booking_any_user(self, booking_id: str) -> Optional[Dict[str, Any]]:
        resp = self.bookings_table.scan(FilterExpression=Attr("booking_id").eq(booking_id), Limit=5)
        items = resp.get("Items", [])
        return from_dynamo(items[0]) if items else None

    def update_booking(self, user_id: str, booking_id: str, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        expr_parts, expr_names, expr_values = [], {}, {}
        for idx, (k, v) in enumerate(updates.items()):
            nk, vk = f"#k{idx}", f":v{idx}"
            expr_parts.append(f"{nk} = {vk}")
            expr_names[nk] = k
            expr_values[vk] = to_dynamo(v)
        resp = self.bookings_table.update_item(
            Key={"user_id": user_id, "booking_id": booking_id},
            UpdateExpression="SET " + ", ".join(expr_parts),
            ExpressionAttributeNames=expr_names,
            ExpressionAttributeValues=expr_values,
            ReturnValues="ALL_NEW",
        )
        return from_dynamo(resp.get("Attributes"))

    # Notifications
    def save_notification(self, notification: Dict[str, Any]) -> Dict[str, Any]:
        self.notifications_table.put_item(Item=to_dynamo(notification))
        return dict(notification)

    def list_notifications_by_user(self, user_id: str) -> List[Dict[str, Any]]:
        resp = self.notifications_table.query(KeyConditionExpression=Key("user_id").eq(user_id))
        items = [from_dynamo(n) for n in resp.get("Items", [])]
        items.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return items

    def list_all_notifications(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        resp = self.notifications_table.scan()
        items.extend(resp.get("Items", []))
        while "LastEvaluatedKey" in resp:
            resp = self.notifications_table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
            items.extend(resp.get("Items", []))
        parsed = [from_dynamo(n) for n in items]
        parsed.sort(key=lambda x: x.get("created_at", ""), reverse=True)
        return parsed


# ---------------------------------------------------------------------------
# Amazon SNS Notification Service (Real Publish in AWS Mode / Simulated Locally)
# ---------------------------------------------------------------------------
class NotificationService:
    def __init__(self, store: Any, mode: str, region: str, topic_arn: str):
        self.store = store
        self.mode = mode
        self.region = region
        self.topic_arn = topic_arn
        self._sns_client = None
        if mode == "aws" and topic_arn:
            cfg = BotoConfig(region_name=region, connect_timeout=4, read_timeout=6, retries={"max_attempts": 2})
            self._sns_client = boto3.client("sns", config=cfg)

    def dispatch(
        self,
        user_id: str,
        recipient: str,
        event_type: str,
        subject: str,
        message: str,
        related_booking_id: str = "",
    ) -> Dict[str, Any]:
        notification_id = f"ntf-{uuid.uuid4().hex[:10]}"
        sns_message_id = f"sim-msg-{uuid.uuid4().hex[:8]}"
        delivery_status = "SIMULATED"
        channel = "SNS Email (Simulated)"
        error_detail = None

        if self._sns_client and self.topic_arn:
            try:
                resp = self._sns_client.publish(
                    TopicArn=self.topic_arn,
                    Subject=subject[:100],
                    Message=message,
                    MessageAttributes={
                        "event_type": {"DataType": "String", "StringValue": event_type},
                        "recipient_email": {"DataType": "String", "StringValue": recipient},
                        "service": {"DataType": "String", "StringValue": "TravelGo"},
                    },
                )
                sns_message_id = resp.get("MessageId", sns_message_id)
                delivery_status = "PUBLISHED"
                channel = "Amazon SNS Topic"
            except (ClientError, BotoCoreError) as exc:
                logger.error("Amazon SNS publish failed: %s", exc)
                delivery_status = "FAILED"
                channel = "Amazon SNS Topic"
                error_detail = str(exc)

        record = {
            "user_id": user_id,
            "notification_id": notification_id,
            "event_type": event_type,
            "subject": subject,
            "message": message,
            "recipient": recipient,
            "channel": channel,
            "delivery_status": delivery_status,
            "sns_message_id": sns_message_id,
            "related_booking_id": related_booking_id,
            "topic_arn": self.topic_arn if self.topic_arn else "local://travelgo-sns-simulator",
            "created_at": utc_now_iso(),
        }
        if error_detail:
            record["error"] = error_detail

        try:
            self.store.save_notification(record)
        except Exception as exc:
            logger.error("Failed to persist notification log: %s", exc)

        logger.info("[%s] %s -> %s (%s): %s", delivery_status, event_type, recipient, sns_message_id, subject)
        return record


# ---------------------------------------------------------------------------
# Backend Initialization
# ---------------------------------------------------------------------------
def init_backends() -> Tuple[Any, NotificationService, str]:
    reason = "Explicitly configured via TRAVELGO_MODE=demo"
    if TRAVELGO_MODE_CONFIG == "demo":
        store = LocalDemoStore(DEMO_DATA_PATH)
        return store, NotificationService(store, "demo", AWS_REGION, SNS_TOPIC_ARN), reason

    try:
        # Probe default credential chain cleanly before attempting DynamoDB calls
        probe_session = boto3.Session(region_name=AWS_REGION)
        creds = probe_session.get_credentials()
        if creds is None:
            raise NoCredentialsError()
        store = DynamoDBStore(AWS_REGION)
        reason = f"Connected to Amazon DynamoDB in {AWS_REGION} via IAM/default credential chain"
        logger.info(reason)
        return store, NotificationService(store, "aws", AWS_REGION, SNS_TOPIC_ARN), reason
    except (NoCredentialsError, PartialCredentialsError, ClientError, BotoCoreError) as exc:
        if TRAVELGO_MODE_CONFIG == "aws":
            logger.error("TRAVELGO_MODE=aws requested, but AWS backend initialization failed: %s", exc)
            raise
        reason = f"Local demo mode active (AWS unavailable: {exc.__class__.__name__})"
        logger.info("%s — using persistent JSON store at %s", reason, DEMO_DATA_PATH)
        store = LocalDemoStore(DEMO_DATA_PATH)
        return store, NotificationService(store, "demo", AWS_REGION, SNS_TOPIC_ARN), reason


db_store, notifier, RUNTIME_MODE_REASON = init_backends()


# ---------------------------------------------------------------------------
# Auth Helpers & Context Processor
# ---------------------------------------------------------------------------
def current_user() -> Optional[Dict[str, Any]]:
    uid = session.get("user_id")
    if not uid:
        return None
    user = db_store.get_user_by_id(uid)
    return user


def login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Please sign in to continue."}), 401
            return redirect(url_for("auth_page", next=request.path))
        return fn(*args, **kwargs)

    return wrapper


def admin_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Authentication required."}), 401
            return redirect(url_for("auth_page", next=request.path))
        if user.get("role") != "admin":
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "error": "Admin privileges required."}), 403
            abort(403)
        return fn(*args, **kwargs)

    return wrapper


@app.context_processor
def inject_globals():
    user = current_user()
    return {
        "current_user": sanitize_user(user) if user else None,
        "runtime_mode": db_store.mode,
        "aws_region": AWS_REGION,
        "sns_configured": bool(SNS_TOPIC_ARN and db_store.mode == "aws"),
        "default_date": default_future_date(7),
        "promo_codes": PROMO_CODES,
    }


# ---------------------------------------------------------------------------
# Error Handlers
# ---------------------------------------------------------------------------
@app.errorhandler(403)
def handle_403(err):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Forbidden"}), 403
    return render_template("error.html", code=403, title="Access restricted", message="You need operator privileges to open the TravelGo Admin Console."), 403


@app.errorhandler(404)
def handle_404(err):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Resource not found"}), 404
    return render_template("error.html", code=404, title="Page not found", message="That route may have departed or changed. Return home to search flights, trains, buses, and stays."), 404


@app.errorhandler(ClientError)
def handle_aws_error(err):
    logger.exception("Unhandled AWS ClientError: %s", err)
    return jsonify({"ok": False, "error": "An AWS service error occurred. Check IAM permissions and table configuration."}), 502


@app.errorhandler(500)
def handle_500(err):
    logger.exception("Unhandled server error: %s", err)
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "Internal server error. Please try again."}), 500
    return render_template("error.html", code=500, title="Something went wrong", message="An unexpected issue occurred while processing your request."), 500


# ---------------------------------------------------------------------------
# HTML Page Routes
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    all_listings = db_store.list_listings()
    featured = [x for x in all_listings if x.get("featured")][:6]
    destinations = _build_destination_cards(all_listings)
    return render_template("index.html", featured=featured, destinations=destinations)


@app.route("/search")
def search_page():
    return render_template(
        "search.html",
        initial_type=request.args.get("type", "all").lower(),
        initial_origin=request.args.get("origin", ""),
        initial_destination=request.args.get("destination", ""),
        initial_q=request.args.get("q", ""),
        initial_date=request.args.get("date", default_future_date(7)),
        initial_guests=request.args.get("guests", "1"),
    )


@app.route("/listing/<listing_id>")
def listing_detail(listing_id: str):
    item = db_store.get_listing(listing_id)
    if not item or not item.get("active", True):
        abort(404)
    travel_date = request.args.get("date", default_future_date(7))
    return render_template("listing_detail.html", listing=item, initial_date=travel_date)


@app.route("/bookings")
@login_required
def bookings_page():
    return render_template("bookings.html")


@app.route("/profile")
@login_required
def profile_page():
    return render_template("profile.html")


@app.route("/auth")
def auth_page():
    if current_user():
        return redirect(url_for("bookings_page"))
    return render_template("auth.html", mode=request.args.get("mode", "login"), next_url=request.args.get("next", "/"))


@app.route("/admin")
@admin_required
def admin_page():
    return render_template("admin.html")


def _build_destination_cards(listings: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    curated = [
        {"city": "Goa", "tagline": "Sunlit beaches & Konkan rail", "image": "/static/images/dest_goa.jpg"},
        {"city": "Jaipur", "tagline": "Sandstone palaces & weekend hops", "image": "/static/images/dest_jaipur.jpg"},
        {"city": "Kochi", "tagline": "Serene lagoons & coastal flights", "image": "/static/images/dest_kerala.jpg"},
        {"city": "Bengaluru", "tagline": "Boutique stays & fast corridors", "image": "/static/images/mode_hotel.jpg"},
    ]
    out = []
    for c in curated:
        matches = [
            x for x in listings
            if x.get("destination", "").lower() == c["city"].lower()
            or x.get("origin", "").lower() == c["city"].lower()
        ]
        min_price = min((float(x["price"]) for x in matches), default=0)
        modes = sorted({x["travel_type"] for x in matches})
        out.append({**c, "options_count": len(matches), "starting_price": min_price, "modes": modes})
    return out


# ---------------------------------------------------------------------------
# REST API: Health & Cloud Status
# ---------------------------------------------------------------------------
@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify({
        "ok": True,
        "service": "TravelGo Cloud Travel Booking Platform",
        "mode": db_store.mode,
        "mode_reason": RUNTIME_MODE_REASON,
        "aws_region": AWS_REGION,
        "tables": {
            "users": USERS_TABLE_NAME,
            "listings": LISTINGS_TABLE_NAME,
            "bookings": BOOKINGS_TABLE_NAME,
            "notifications": NOTIFICATIONS_TABLE_NAME,
        },
        "sns_topic_configured": bool(SNS_TOPIC_ARN),
        "sns_delivery_mode": "Amazon SNS Publish" if (db_store.mode == "aws" and SNS_TOPIC_ARN) else "Local Simulation",
        "timestamp": utc_now_iso(),
    })


# ---------------------------------------------------------------------------
# REST API: Authentication & Profile
# ---------------------------------------------------------------------------
@app.route("/api/auth/register", methods=["POST"])
def api_register():
    payload = request.get_json(silent=True) or {}
    full_name = str(payload.get("full_name", "")).strip()
    email = str(payload.get("email", "")).strip().lower()
    phone = str(payload.get("phone", "")).strip()
    password = str(payload.get("password", ""))
    home_city = str(payload.get("home_city", "")).strip()
    sns_email = bool(payload.get("sns_email_alerts", True))

    if len(full_name) < 2:
        return jsonify({"ok": False, "error": "Please enter your full name (at least 2 characters)."}), 400
    if not is_valid_email(email):
        return jsonify({"ok": False, "error": "Please enter a valid email address."}), 400
    if len(password) < 6:
        return jsonify({"ok": False, "error": "Password must be at least 6 characters long."}), 400
    if db_store.get_user_by_email(email):
        return jsonify({"ok": False, "error": "An account with this email already exists."}), 409

    user = {
        "user_id": f"usr-{uuid.uuid4().hex[:10]}",
        "full_name": full_name,
        "email": email,
        "phone": phone,
        "role": "traveller",
        "password_hash": generate_password_hash(password),
        "sns_email_alerts": sns_email,
        "sns_sms_alerts": bool(payload.get("sns_sms_alerts", False)),
        "home_city": home_city,
        "created_at": utc_now_iso(),
    }
    db_store.create_user(user)
    session.permanent = True
    session["user_id"] = user["user_id"]

    if sns_email:
        notifier.dispatch(
            user_id=user["user_id"],
            recipient=email,
            event_type="ACCOUNT_REGISTERED",
            subject="Welcome to TravelGo • Instant Alerts Activated",
            message=(
                f"Hi {full_name}, welcome to TravelGo! Your unified account for flights, trains, buses, "
                "and hotels is ready. Real-time booking and cancellation alerts are enabled for this email."
            ),
        )

    return jsonify({"ok": True, "user": sanitize_user(user), "message": "Account created successfully."}), 201


@app.route("/api/auth/login", methods=["POST"])
def api_login():
    payload = request.get_json(silent=True) or {}
    email = str(payload.get("email", "")).strip().lower()
    password = str(payload.get("password", ""))

    if not email or not password:
        return jsonify({"ok": False, "error": "Email and password are required."}), 400

    user = db_store.get_user_by_email(email)
    if not user or not check_password_hash(user["password_hash"], password):
        return jsonify({"ok": False, "error": "Invalid email or password."}), 401

    session.permanent = True
    session["user_id"] = user["user_id"]
    return jsonify({"ok": True, "user": sanitize_user(user), "message": f"Welcome back, {user['full_name']}."})


@app.route("/api/auth/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True, "message": "Signed out safely."})


@app.route("/api/auth/me", methods=["GET"])
def api_me():
    user = current_user()
    if not user:
        return jsonify({"ok": True, "authenticated": False, "user": None})
    return jsonify({"ok": True, "authenticated": True, "user": sanitize_user(user)})


@app.route("/api/profile", methods=["PUT"])
@login_required
def api_update_profile():
    user = current_user()
    payload = request.get_json(silent=True) or {}
    updates: Dict[str, Any] = {}

    if "full_name" in payload:
        name = str(payload["full_name"]).strip()
        if len(name) < 2:
            return jsonify({"ok": False, "error": "Full name must be at least 2 characters."}), 400
        updates["full_name"] = name
    if "phone" in payload:
        updates["phone"] = str(payload["phone"]).strip()
    if "home_city" in payload:
        updates["home_city"] = str(payload["home_city"]).strip()
    if "sns_email_alerts" in payload:
        updates["sns_email_alerts"] = bool(payload["sns_email_alerts"])
    if "sns_sms_alerts" in payload:
        updates["sns_sms_alerts"] = bool(payload["sns_sms_alerts"])

    updated = db_store.update_user(user["user_id"], updates)
    return jsonify({"ok": True, "user": sanitize_user(updated), "message": "Profile & alert preferences updated."})


# ---------------------------------------------------------------------------
# REST API: Unified Search & Listings
# ---------------------------------------------------------------------------
@app.route("/api/listings", methods=["GET"])
def api_listings():
    travel_type = request.args.get("type", "all").strip().lower()
    origin = request.args.get("origin", "").strip().lower()
    destination = request.args.get("destination", "").strip().lower()
    q = request.args.get("q", "").strip().lower()
    max_price = request.args.get("max_price", type=float)
    min_rating = request.args.get("min_rating", type=float)
    guests = request.args.get("guests", default=1, type=int) or 1
    sort_by = request.args.get("sort", "recommended").strip().lower()
    featured_only = request.args.get("featured", "0") == "1"

    items = db_store.list_listings()

    if travel_type and travel_type != "all":
        items = [x for x in items if x.get("travel_type") == travel_type]
    if origin:
        items = [
            x for x in items
            if origin in x.get("origin", "").lower() or origin in x.get("origin_code", "").lower()
        ]
    if destination:
        items = [
            x for x in items
            if destination in x.get("destination", "").lower()
            or destination in x.get("destination_code", "").lower()
            or destination in x.get("title", "").lower()
        ]
    if q:
        items = [
            x for x in items
            if q in x.get("title", "").lower()
            or q in x.get("operator", "").lower()
            or q in x.get("origin", "").lower()
            or q in x.get("destination", "").lower()
            or q in x.get("code", "").lower()
            or q in x.get("cabin_or_class", "").lower()
        ]
    if max_price is not None and max_price > 0:
        items = [x for x in items if float(x.get("price", 0)) <= max_price]
    if min_rating is not None and min_rating > 0:
        items = [x for x in items if float(x.get("rating", 0)) >= min_rating]
    if featured_only:
        items = [x for x in items if x.get("featured")]
    if guests > 1:
        items = [x for x in items if int(x.get("available_units", 0)) >= guests]

    if sort_by == "price_asc":
        items.sort(key=lambda x: float(x.get("price", 0)))
    elif sort_by == "price_desc":
        items.sort(key=lambda x: float(x.get("price", 0)), reverse=True)
    elif sort_by == "rating":
        items.sort(key=lambda x: float(x.get("rating", 0)), reverse=True)
    else:
        items.sort(key=lambda x: (not x.get("featured", False), -float(x.get("rating", 0))))

    return jsonify({"ok": True, "count": len(items), "listings": items})


@app.route("/api/listings/<listing_id>", methods=["GET"])
def api_listing_detail(listing_id: str):
    item = db_store.get_listing(listing_id)
    if not item or not item.get("active", True):
        return jsonify({"ok": False, "error": "Listing not found."}), 404
    return jsonify({"ok": True, "listing": item})


@app.route("/api/destinations", methods=["GET"])
def api_destinations():
    listings = db_store.list_listings()
    return jsonify({"ok": True, "destinations": _build_destination_cards(listings)})


@app.route("/api/fare-preview", methods=["POST"])
def api_fare_preview():
    payload = request.get_json(silent=True) or {}
    listing_id = str(payload.get("listing_id", "")).strip()
    guests = max(1, min(10, int(payload.get("guests", 1) or 1)))
    nights = max(1, min(30, int(payload.get("nights", 1) or 1)))
    promo_code = str(payload.get("promo_code", "")).strip()

    item = db_store.get_listing(listing_id)
    if not item:
        return jsonify({"ok": False, "error": "Listing not found."}), 404
    fare = calculate_fare(item["price"], guests, item["travel_type"], nights=nights, promo_code=promo_code)
    promo_error = None
    if promo_code and not fare["promo"]:
        promo_error = "Promo code is invalid or minimum order value not met."
    return jsonify({"ok": True, "fare": fare, "promo_error": promo_error})


# ---------------------------------------------------------------------------
# REST API: Bookings CRUD + Instant SNS Alerts
# ---------------------------------------------------------------------------
@app.route("/api/bookings", methods=["GET"])
@login_required
def api_list_bookings():
    user = current_user()
    status_filter = request.args.get("status", "all").strip().upper()
    items = db_store.list_bookings_by_user(user["user_id"])
    if status_filter in VALID_BOOKING_STATUSES:
        items = [b for b in items if b.get("status") == status_filter]
    return jsonify({"ok": True, "count": len(items), "bookings": items})


@app.route("/api/bookings/<booking_id>", methods=["GET"])
@login_required
def api_get_booking(booking_id: str):
    user = current_user()
    booking = db_store.get_booking(user["user_id"], booking_id)
    if not booking and user.get("role") == "admin":
        booking = db_store.get_booking_any_user(booking_id)
    if not booking:
        return jsonify({"ok": False, "error": "Booking not found."}), 404
    return jsonify({"ok": True, "booking": booking, "refund_preview": calculate_refund(booking)})


@app.route("/api/bookings", methods=["POST"])
@login_required
def api_create_booking():
    user = current_user()
    payload = request.get_json(silent=True) or {}

    listing_id = str(payload.get("listing_id", "")).strip()
    travel_date = str(payload.get("travel_date", "")).strip()
    check_out_date = str(payload.get("check_out_date", "")).strip()
    lead_passenger = str(payload.get("lead_passenger", "") or user["full_name"]).strip()
    contact_email = str(payload.get("contact_email", "") or user["email"]).strip().lower()
    contact_phone = str(payload.get("contact_phone", "") or user.get("phone", "")).strip()
    special_requests = str(payload.get("special_requests", "")).strip()[:240]
    promo_code = str(payload.get("promo_code", "")).strip()

    try:
        guests = int(payload.get("guests", 1))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Traveller/room count must be a valid number."}), 400
    if guests < 1 or guests > 10:
        return jsonify({"ok": False, "error": "Please select between 1 and 10 travellers/rooms."}), 400

    if not travel_date:
        return jsonify({"ok": False, "error": "Please select a travel or check-in date."}), 400
    try:
        dep_dt = datetime.strptime(travel_date, "%Y-%m-%d").date()
        if dep_dt < datetime.now(timezone.utc).date():
            return jsonify({"ok": False, "error": "Travel date cannot be in the past."}), 400
    except ValueError:
        return jsonify({"ok": False, "error": "Travel date must use YYYY-MM-DD format."}), 400

    if not is_valid_email(contact_email):
        return jsonify({"ok": False, "error": "Please provide a valid contact email for booking alerts."}), 400
    if len(lead_passenger) < 2:
        return jsonify({"ok": False, "error": "Please provide the lead traveller name."}), 400

    listing = db_store.get_listing(listing_id)
    if not listing or not listing.get("active", True):
        return jsonify({"ok": False, "error": "Selected travel option is no longer available."}), 404

    nights = 1
    if listing["travel_type"] == "hotel":
        if check_out_date:
            try:
                out_dt = datetime.strptime(check_out_date, "%Y-%m-%d").date()
                if out_dt <= dep_dt:
                    return jsonify({"ok": False, "error": "Check-out date must be after check-in date."}), 400
                nights = min(30, (out_dt - dep_dt).days)
            except ValueError:
                return jsonify({"ok": False, "error": "Invalid check-out date format."}), 400
        else:
            check_out_date = (dep_dt + timedelta(days=1)).strftime("%Y-%m-%d")
    else:
        check_out_date = ""

    # Atomic seat/room check & decrement
    ok_units, updated_listing = db_store.adjust_listing_availability(listing_id, -guests)
    if not ok_units:
        left = updated_listing.get("available_units", 0) if updated_listing else 0
        return jsonify({
            "ok": False,
            "error": f"Only {left} seat(s)/room(s) remaining for this option. Please adjust your count.",
        }), 409

    fare = calculate_fare(listing["price"], guests, listing["travel_type"], nights=nights, promo_code=promo_code)
    pnr = generate_pnr(listing["travel_type"])
    now = utc_now_iso()
    booking = {
        "user_id": user["user_id"],
        "booking_id": f"bk-{uuid.uuid4().hex[:10]}",
        "pnr": pnr,
        "listing_id": listing_id,
        "travel_type": listing["travel_type"],
        "title": listing["title"],
        "operator": listing["operator"],
        "origin": listing["origin"],
        "destination": listing["destination"],
        "departure_time": listing["departure_time"],
        "arrival_time": listing["arrival_time"],
        "cabin_or_class": listing["cabin_or_class"],
        "travel_date": travel_date,
        "check_out_date": check_out_date,
        "nights": nights,
        "guests": guests,
        "lead_passenger": lead_passenger,
        "contact_email": contact_email,
        "contact_phone": contact_phone,
        "special_requests": special_requests,
        "fare_breakdown": fare,
        "total_amount": fare["total_amount"],
        "currency": "INR",
        "status": "CONFIRMED",
        "refund_info": None,
        "created_at": now,
        "updated_at": now,
    }

    try:
        db_store.create_booking(booking)
    except Exception:
        # Roll back availability decrement on unexpected write failure
        db_store.adjust_listing_availability(listing_id, guests)
        raise

    notification = None
    if user.get("sns_email_alerts", True):
        route_text = (
            f"{listing['destination']} ({nights} night{'s' if nights > 1 else ''})"
            if listing["travel_type"] == "hotel"
            else f"{listing['origin']} → {listing['destination']}"
        )
        notification = notifier.dispatch(
            user_id=user["user_id"],
            recipient=contact_email,
            event_type="BOOKING_CONFIRMED",
            subject=f"TravelGo Confirmation • PNR {pnr} ({route_text})",
            message=(
                f"Hi {lead_passenger},\n"
                f"Your {listing['travel_type']} booking ({listing['title']}) is CONFIRMED.\n"
                f"PNR: {pnr} | Date: {travel_date} | Travellers/Rooms: {guests}\n"
                f"Total Paid: ₹{fare['total_amount']:,.2f}\n"
                "Manage or cancel anytime under My Bookings on TravelGo."
            ),
            related_booking_id=booking["booking_id"],
        )

    return jsonify({
        "ok": True,
        "booking": booking,
        "notification": notification,
        "message": f"Booking confirmed! PNR {pnr}.",
    }), 201


@app.route("/api/bookings/<booking_id>/cancel", methods=["POST"])
@login_required
def api_cancel_booking(booking_id: str):
    user = current_user()
    payload = request.get_json(silent=True) or {}
    reason = str(payload.get("reason", "Change of travel plans")).strip()[:200]

    booking = db_store.get_booking(user["user_id"], booking_id)
    if not booking and user.get("role") == "admin":
        booking = db_store.get_booking_any_user(booking_id)
    if not booking:
        return jsonify({"ok": False, "error": "Booking not found."}), 404
    if booking.get("status") == "CANCELLED":
        return jsonify({"ok": False, "error": "This booking is already cancelled."}), 409

    refund_info = calculate_refund(booking)
    refund_info["reason"] = reason
    refund_info["cancelled_at"] = utc_now_iso()

    updated = db_store.update_booking(
        booking["user_id"],
        booking_id,
        {
            "status": "CANCELLED",
            "refund_info": refund_info,
            "updated_at": utc_now_iso(),
        },
    )
    # Restore availability to inventory
    db_store.adjust_listing_availability(booking["listing_id"], int(booking.get("guests", 1)))

    notification = notifier.dispatch(
        user_id=booking["user_id"],
        recipient=booking.get("contact_email", user["email"]),
        event_type="BOOKING_CANCELLED",
        subject=f"TravelGo Cancellation • PNR {booking['pnr']} Refund Initiated",
        message=(
            f"Hi {booking.get('lead_passenger', 'Traveller')},\n"
            f"Your booking {booking['title']} (PNR: {booking['pnr']}) has been CANCELLED.\n"
            f"Reason: {reason}\n"
            f"Refund Amount: ₹{refund_info['refund_amount']:,.2f} ({refund_info['refund_percent']}% of ₹{booking['total_amount']:,.2f})."
        ),
        related_booking_id=booking_id,
    )

    return jsonify({
        "ok": True,
        "booking": updated,
        "refund_info": refund_info,
        "notification": notification,
        "message": f"Booking cancelled. Estimated refund: ₹{refund_info['refund_amount']:,.2f}.",
    })


# ---------------------------------------------------------------------------
# REST API: Notifications (Amazon SNS Log + Test Dispatch)
# ---------------------------------------------------------------------------
@app.route("/api/notifications", methods=["GET"])
@login_required
def api_notifications():
    user = current_user()
    scope = request.args.get("scope", "mine")
    if scope == "all" and user.get("role") == "admin":
        items = db_store.list_all_notifications()
    else:
        items = db_store.list_notifications_by_user(user["user_id"])
    return jsonify({"ok": True, "count": len(items), "notifications": items})


@app.route("/api/notifications/test", methods=["POST"])
@login_required
def api_test_notification():
    user = current_user()
    record = notifier.dispatch(
        user_id=user["user_id"],
        recipient=user["email"],
        event_type="TEST_ALERT",
        subject="TravelGo SNS Test Alert • Connectivity Verified",
        message=(
            f"Hi {user['full_name']}, this test notification confirms TravelGo alerts are active "
            f"({('Amazon SNS live topic' if (db_store.mode == 'aws' and SNS_TOPIC_ARN) else 'local SNS simulator')})."
        ),
    )
    return jsonify({"ok": True, "notification": record, "message": f"Test alert dispatched ({record['delivery_status']})."})


# ---------------------------------------------------------------------------
# REST API: Admin Operations Console
# ---------------------------------------------------------------------------
@app.route("/api/admin/overview", methods=["GET"])
@admin_required
def api_admin_overview():
    listings = db_store.list_listings(include_inactive=True)
    bookings = db_store.list_all_bookings()
    notifications = db_store.list_all_notifications()

    confirmed = [b for b in bookings if b.get("status") == "CONFIRMED"]
    cancelled = [b for b in bookings if b.get("status") == "CANCELLED"]
    gross_revenue = round(sum(float(b.get("total_amount", 0)) for b in confirmed), 2)
    refunds_total = round(sum(float((b.get("refund_info") or {}).get("refund_amount", 0)) for b in cancelled), 2)

    by_mode = {}
    for m in VALID_TRAVEL_TYPES:
        by_mode[m] = {
            "listings": sum(1 for x in listings if x.get("travel_type") == m and x.get("active", True)),
            "bookings": sum(1 for b in confirmed if b.get("travel_type") == m),
        }

    return jsonify({
        "ok": True,
        "kpis": {
            "active_listings": sum(1 for x in listings if x.get("active", True)),
            "total_bookings": len(bookings),
            "confirmed_bookings": len(confirmed),
            "cancelled_bookings": len(cancelled),
            "gross_revenue": gross_revenue,
            "refunds_total": refunds_total,
            "notifications_sent": len(notifications),
        },
        "by_mode": by_mode,
        "runtime": {
            "mode": db_store.mode,
            "mode_reason": RUNTIME_MODE_REASON,
            "aws_region": AWS_REGION,
            "sns_topic_configured": bool(SNS_TOPIC_ARN),
        },
    })


@app.route("/api/admin/bookings", methods=["GET"])
@admin_required
def api_admin_bookings():
    return jsonify({"ok": True, "bookings": db_store.list_all_bookings()})


@app.route("/api/admin/listings", methods=["GET"])
@admin_required
def api_admin_list_listings():
    return jsonify({"ok": True, "listings": db_store.list_listings(include_inactive=True)})


@app.route("/api/admin/listings", methods=["POST"])
@admin_required
def api_admin_create_listing():
    payload = request.get_json(silent=True) or {}
    travel_type = str(payload.get("travel_type", "")).strip().lower()
    if travel_type not in VALID_TRAVEL_TYPES:
        return jsonify({"ok": False, "error": "travel_type must be flight, train, bus, or hotel."}), 400

    title = str(payload.get("title", "")).strip()
    operator = str(payload.get("operator", "")).strip()
    origin = str(payload.get("origin", "")).strip()
    destination = str(payload.get("destination", "")).strip()
    if not all([title, operator, origin, destination]):
        return jsonify({"ok": False, "error": "Title, operator, origin, and destination are required."}), 400

    try:
        price = float(payload.get("price", 0))
        available_units = int(payload.get("available_units", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Price and available units must be numeric."}), 400
    if price <= 0 or available_units < 0:
        return jsonify({"ok": False, "error": "Price must be > 0 and available units must be >= 0."}), 400

    default_images = {
        "flight": "/static/images/hero_travel.jpg",
        "train": "/static/images/mode_train.jpg",
        "bus": "/static/images/mode_bus.jpg",
        "hotel": "/static/images/mode_hotel.jpg",
    }
    amenities_raw = payload.get("amenities", [])
    if isinstance(amenities_raw, str):
        amenities = [a.strip() for a in amenities_raw.split(",") if a.strip()]
    else:
        amenities = [str(a).strip() for a in amenities_raw if str(a).strip()]

    listing = {
        "listing_id": f"{travel_type[:3]}-{uuid.uuid4().hex[:8]}",
        "travel_type": travel_type,
        "title": title,
        "operator": operator,
        "code": str(payload.get("code", f"TG-{uuid.uuid4().hex[:4].upper()}")).strip(),
        "origin": origin,
        "origin_code": str(payload.get("origin_code", origin[:3].upper())).strip(),
        "destination": destination,
        "destination_code": str(payload.get("destination_code", destination[:3].upper())).strip(),
        "departure_time": str(payload.get("departure_time", "09:00")).strip(),
        "arrival_time": str(payload.get("arrival_time", "12:00")).strip(),
        "duration": str(payload.get("duration", "Per night" if travel_type == "hotel" else "3h 00m")).strip(),
        "cabin_or_class": str(payload.get("cabin_or_class", "Standard")).strip(),
        "stops": str(payload.get("stops", "Direct")).strip(),
        "price": round(price, 2),
        "available_units": available_units,
        "total_units": max(available_units, int(payload.get("total_units", available_units) or available_units)),
        "rating": min(5.0, max(1.0, float(payload.get("rating", 4.5) or 4.5))),
        "reviews_count": int(payload.get("reviews_count", 1) or 1),
        "image": str(payload.get("image") or default_images[travel_type]).strip(),
        "featured": bool(payload.get("featured", False)),
        "badge": str(payload.get("badge", "New")).strip(),
        "amenities": amenities or ["Instant Confirmation", "SNS Alerts"],
        "description": str(payload.get("description", "Added via TravelGo Operations Console.")).strip(),
        "active": True,
        "created_at": utc_now_iso(),
    }
    db_store.create_listing(listing)
    return jsonify({"ok": True, "listing": listing, "message": f"Added listing {listing['title']}."}), 201


@app.route("/api/admin/listings/<listing_id>", methods=["PUT"])
@admin_required
def api_admin_update_listing(listing_id: str):
    existing = db_store.get_listing(listing_id)
    if not existing:
        return jsonify({"ok": False, "error": "Listing not found."}), 404

    payload = request.get_json(silent=True) or {}
    updates: Dict[str, Any] = {}
    allowed_str = ("title", "operator", "origin", "destination", "departure_time", "arrival_time", "duration", "cabin_or_class", "badge", "description", "code")
    for key in allowed_str:
        if key in payload:
            updates[key] = str(payload[key]).strip()
    if "price" in payload:
        price = float(payload["price"])
        if price <= 0:
            return jsonify({"ok": False, "error": "Price must be positive."}), 400
        updates["price"] = round(price, 2)
    if "available_units" in payload:
        units = int(payload["available_units"])
        if units < 0:
            return jsonify({"ok": False, "error": "Available units cannot be negative."}), 400
        updates["available_units"] = units
        updates["total_units"] = max(units, int(existing.get("total_units", units)))
    if "featured" in payload:
        updates["featured"] = bool(payload["featured"])
    if "active" in payload:
        updates["active"] = bool(payload["active"])

    updated = db_store.update_listing(listing_id, updates)
    return jsonify({"ok": True, "listing": updated, "message": "Listing updated successfully."})


@app.route("/api/admin/listings/<listing_id>", methods=["DELETE"])
@admin_required
def api_admin_delete_listing(listing_id: str):
    existing = db_store.get_listing(listing_id)
    if not existing:
        return jsonify({"ok": False, "error": "Listing not found."}), 404
    db_store.delete_listing(listing_id)
    return jsonify({"ok": True, "message": f"Deleted listing {existing['title']}."})


@app.route("/api/admin/aws-config", methods=["GET"])
@admin_required
def api_admin_aws_config():
    return jsonify({
        "ok": True,
        "region": AWS_REGION,
        "mode": db_store.mode,
        "tables": [
            {"name": USERS_TABLE_NAME, "pk": "user_id (S)", "sk": "—", "gsi": "email-index (email)"},
            {"name": LISTINGS_TABLE_NAME, "pk": "listing_id (S)", "sk": "—", "gsi": "type-index (travel_type, price)"},
            {"name": BOOKINGS_TABLE_NAME, "pk": "user_id (S)", "sk": "booking_id (S)", "gsi": "pnr-index (pnr)"},
            {"name": NOTIFICATIONS_TABLE_NAME, "pk": "user_id (S)", "sk": "notification_id (S)", "gsi": "—"},
        ],
        "sns_topic_arn_set": bool(SNS_TOPIC_ARN),
        "auth_strategy": "EC2 IAM Instance Profile / Boto3 Default Credential Provider Chain (no static keys)",
    })


if __name__ == "__main__":
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "5000"))
    debug_flag = os.getenv("FLASK_DEBUG", "0") == "1"
    logger.info("Starting TravelGo on http://%s:%s (mode=%s)", host, port, db_store.mode)
    app.run(host=host, port=port, debug=debug_flag)
