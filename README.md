# TravelGo — Cloud-Based Travel Booking Platform

A unified, AWS-powered full-stack travel booking platform built with **Python, Flask, Boto3, HTML5, CSS3, and JavaScript** that brings **flights, trains, buses, and boutique hotel stays** under one account with real-time booking & cancellation alerts.

---

## Screenshots

| Homepage & Unified Search | Search Results & Filters |
| :---: | :---: |
| ![TravelGo Homepage](docs/screenshots/01_homepage_hero.png) | ![TravelGo Unified Search](docs/screenshots/02_search_unified.png) |

| Listing Detail & Live Fare Breakdown | Sign In / Create Account |
| :---: | :---: |
| ![TravelGo Listing Detail](docs/screenshots/03_listing_detail.png) | ![TravelGo Auth](docs/screenshots/04_auth.png) |

| My Bookings & SNS Alert Drawer | Admin Operations Console |
| :---: | :---: |
| ![TravelGo Bookings and SNS Alerts](docs/screenshots/05_bookings_sns_drawer.png) | ![TravelGo Admin Console](docs/screenshots/06_admin_console.png) |

---

## 1. Problem Statement

Travellers routinely switch between separate sites to book flights, trains, buses, and hotels—making trip planning slow and fragmented, with inconsistent confirmation or cancellation notifications. Travel providers also need scalable storage and secure, keyless cloud access. **TravelGo** solves this with a single responsive web platform backed by **Amazon DynamoDB**, **Amazon SNS**, **AWS IAM**, and **Amazon EC2**.

---

## 2. Key Features

- **Unified Multi-Mode Search:** Search and filter across **Flights, Trains, Buses, and Hotels** with origin/destination, keyword, rating, price slider, seat/room availability, and sorting.
- **End-to-End Booking Engine:** Server-side fare, GST (5% transit / 12% hotels), platform fee, promo code validation (`TRAVEL10`, `FIRST500`, `AWSCLOUD`), atomic seat/room decrement, and unique PNR generation.
- **Instant Cancellation & Refund Policy:** Time-window refund calculation (90% >72h, 75% 24–72h, 50% <24h), automatic inventory restoration, and instant alert dispatch.
- **Real-Time SNS Notification Feed:** Publishes real alerts via **Amazon SNS** in AWS mode, or simulates and persists them in Local Demo Mode—visible in the slide-over notification drawer, Profile page, and Admin Console.
- **Printable E-Tickets:** Clean boarding pass / reservation modal with one-click PNR copy and print/PDF support.
- **User Accounts & Profile:** Salted password hashing (Werkzeug), HttpOnly session cookies, SNS email/SMS preference toggles, and one-click test SNS alert button.
- **Admin Operations Console:** KPI metrics, full **CRUD** inventory manager for all travel modes, platform bookings monitor, SNS alert log, and AWS architecture blueprint view.
- **Dual-Mode Architecture:** Runs natively on AWS DynamoDB + SNS via EC2 IAM Instance Profiles, and falls back gracefully to persistent local JSON storage (`instance/demo_data.json`) when offline.

---

## 3. Technology Stack

| Layer | Technology |
| --- | --- |
| Backend | Python 3.12, Flask 3.1, Gunicorn |
| AWS SDK | Boto3 1.35 (default credential provider chain) |
| Frontend | HTML5, Vanilla CSS3, Vanilla JavaScript |
| Database | Amazon DynamoDB (AWS Mode) / persistent JSON (Demo Mode) |
| Notifications | Amazon SNS (AWS Mode) / local simulator (Demo Mode) |
| Access Management | AWS IAM Roles & EC2 Instance Profiles |
| Hosting | Amazon EC2 (Ubuntu / Amazon Linux) |

---

## 4. Folder Structure

```text
/
├── app.py                  # Single-file Flask backend (routes, APIs, DynamoDB, SNS, demo store)
├── requirements.txt        # Python dependencies
├── README.md               # Project & AWS deployment documentation
├── .env.example            # Non-secret environment variable template
├── .gitignore
├── docs/
│   └── iam-policy.json     # Least-privilege EC2 IAM Role policy
├── templates/
│   ├── base.html
│   ├── index.html
│   ├── search.html
│   ├── listing_detail.html
│   ├── bookings.html
│   ├── auth.html
│   ├── profile.html
│   ├── admin.html
│   └── error.html
├── static/
│   ├── css/style.css       # Editorial responsive design system
│   ├── js/script.js        # API client, toast, drawer, and UI helpers
│   └── images/             # Travel photography assets
└── instance/
    └── demo_data.json      # Auto-created persistent local demo database
```

---

## 5. Application Architecture

```text
Traveller / Admin Browser
          │
          ▼
  Amazon EC2 (Nginx → Gunicorn → Flask app.py)
     │  Uses IAM Instance Profile (Zero hardcoded keys)
     ├──► Amazon DynamoDB (Users, Listings, Bookings, Notifications)
     └──► Amazon SNS Topic (TravelGo-Alerts → Email / SMS subscribers)

Local Dev Fallback (TRAVELGO_MODE=demo or no AWS creds):
  Flask app.py ──► instance/demo_data.json (atomic, thread-safe persistence)
               └──► Local SNS Simulator (logged + surfaced in UI drawer)
```

---

## 6. DynamoDB Table Design

| Table Name | Partition Key | Sort Key | Global Secondary Index |
| --- | --- | --- | --- |
| `TravelGo_Users` | `user_id` (S) | — | `email-index` (`email` S) |
| `TravelGo_Listings` | `listing_id` (S) | — | `type-index` (`travel_type` S, `price` N) |
| `TravelGo_Bookings` | `user_id` (S) | `booking_id` (S) | `pnr-index` (`pnr` S) |
| `TravelGo_Notifications` | `user_id` (S) | `notification_id` (S) | — |

### AWS CLI Commands to Create Tables

```bash
export AWS_REGION=ap-south-1

aws dynamodb create-table --region $AWS_REGION \
  --table-name TravelGo_Users \
  --attribute-definitions AttributeName=user_id,AttributeType=S AttributeName=email,AttributeType=S \
  --key-schema AttributeName=user_id,KeyType=HASH \
  --global-secondary-indexes '[{"IndexName":"email-index","KeySchema":[{"AttributeName":"email","KeyType":"HASH"}],"Projection":{"ProjectionType":"ALL"}}]' \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name TravelGo_Listings \
  --attribute-definitions AttributeName=listing_id,AttributeType=S AttributeName=travel_type,AttributeType=S AttributeName=price,AttributeType=N \
  --key-schema AttributeName=listing_id,KeyType=HASH \
  --global-secondary-indexes '[{"IndexName":"type-index","KeySchema":[{"AttributeName":"travel_type","KeyType":"HASH"},{"AttributeName":"price","KeyType":"RANGE"}],"Projection":{"ProjectionType":"ALL"}}]' \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name TravelGo_Bookings \
  --attribute-definitions AttributeName=user_id,AttributeType=S AttributeName=booking_id,AttributeType=S AttributeName=pnr,AttributeType=S \
  --key-schema AttributeName=user_id,KeyType=HASH AttributeName=booking_id,KeyType=RANGE \
  --global-secondary-indexes '[{"IndexName":"pnr-index","KeySchema":[{"AttributeName":"pnr","KeyType":"HASH"}],"Projection":{"ProjectionType":"ALL"}}]' \
  --billing-mode PAY_PER_REQUEST

aws dynamodb create-table --region $AWS_REGION \
  --table-name TravelGo_Notifications \
  --attribute-definitions AttributeName=user_id,AttributeType=S AttributeName=notification_id,AttributeType=S \
  --key-schema AttributeName=user_id,KeyType=HASH AttributeName=notification_id,KeyType=RANGE \
  --billing-mode PAY_PER_REQUEST
```

---

## 7. Amazon SNS Configuration

```bash
# 1. Create the SNS topic
aws sns create-topic --region ap-south-1 --name TravelGo-Alerts

# 2. Subscribe an email endpoint (confirm via inbox link)
aws sns subscribe --region ap-south-1 \
  --topic-arn arn:aws:sns:ap-south-1:<ACCOUNT_ID>:TravelGo-Alerts \
  --protocol email \
  --notification-endpoint traveller@example.com
```

Export the resulting Topic ARN in your `.env` as `SNS_TOPIC_ARN`.

---

## 8. IAM Role & Security

- Use [`docs/iam-policy.json`](docs/iam-policy.json) (replace `ACCOUNT_ID` and region as needed).
- Create an **IAM Role** for **AWS Service → EC2**, attach the policy, and attach the role as an **Instance Profile** to your EC2 instance.
- **Never** hardcode `AWS_ACCESS_KEY_ID` or `AWS_SECRET_ACCESS_KEY` in code, `.env`, or frontend files. `app.py` relies solely on Boto3's default credential provider chain.

---

## 9. Local Setup & Running

```bash
# 1. Create & activate virtual environment
python3 -m venv .venv
source .venv/bin/activate

# 2. Install dependencies
pip install -r requirements.txt

# 3. Start TravelGo (auto-detects local demo mode when AWS creds are absent)
python app.py
```

Open **http://127.0.0.1:5000** in your browser.

### Pre-Seeded Demo Accounts

| Role | Email | Password |
| --- | --- | --- |
| Traveller | `arjun@travelgo.demo` | `Travel@123` |
| Admin | `admin@travelgo.demo` | `Admin@123` |

---

## 10. Amazon EC2 Deployment Steps

1. Launch an **Ubuntu 24.04 EC2 instance** (`t3.small` or `t2.micro` for demo) with Security Group inbound rules for SSH (`22`, restricted) and HTTP/HTTPS (`80`/`443`).
2. Attach the **TravelGo EC2 IAM Instance Profile** using `docs/iam-policy.json`.
3. Install system packages and clone the project:
   ```bash
   sudo apt-get update && sudo apt-get install -y python3-venv python3-pip nginx
   git clone <your-repo-url> /opt/travelgo && cd /opt/travelgo
   python3 -m venv .venv && source .venv/bin/activate
   pip install -r requirements.txt
   cp .env.example .env
   # Set TRAVELGO_MODE=aws, SNS_TOPIC_ARN, and a generated SECRET_KEY
   ```
4. Run via Gunicorn:
   ```bash
   gunicorn --workers 3 --bind 127.0.0.1:5000 app:app
   ```
5. Configure Nginx to reverse proxy port `80` → `http://127.0.0.1:5000` and manage Gunicorn via `systemd`.

---

## 11. Environment Variables (Non-Secret)

| Variable | Default | Purpose |
| --- | --- | --- |
| `AWS_REGION` | `ap-south-1` | Region for DynamoDB and SNS |
| `TRAVELGO_MODE` | `auto` | `auto`, `aws`, or `demo` |
| `DYNAMODB_USERS_TABLE` | `TravelGo_Users` | Users table name |
| `DYNAMODB_LISTINGS_TABLE` | `TravelGo_Listings` | Travel catalog table name |
| `DYNAMODB_BOOKINGS_TABLE` | `TravelGo_Bookings` | Bookings table name |
| `DYNAMODB_NOTIFICATIONS_TABLE` | `TravelGo_Notifications` | SNS notification log table name |
| `SNS_TOPIC_ARN` | *(empty)* | Amazon SNS Topic ARN for live publish |
| `SECRET_KEY` | *(random ephemeral)* | Flask session signing key |
| `PORT` | `5000` | Server port |

---

## 12. Testing Checklist

- Health endpoint: `curl http://127.0.0.1:5000/api/health`
- Listings search: `curl "http://127.0.0.1:5000/api/listings?type=train&destination=Goa"`
- Register → Search → Book (with promo code) → View E-Ticket → Cancel → Verify refund & SNS alert in drawer → Restart server and confirm data persisted in `instance/demo_data.json`.
- Admin login → Add/Edit/Delete listing → Inspect KPIs, All Bookings, SNS Alert Log, and AWS Cloud Blueprint.
