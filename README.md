#  Setup & Run Guide

## Project Structure


UI/
├── backend/
└── frontend/

---

# Backend Setup (FastAPI)

## 1. Open Terminal

Go to backend folder:

cd UI/backend

---

## 2. Create Virtual Environment

python -m venv venv

---

## 3. Activate Virtual Environment


.\venv\Scripts\activate

from macOS / Linux

source venv/bin/activate 

You should now see:

(venv)

---

## 4. Install Dependencies

pip install -r requirements.txt

---

## 5. Run Backend Server


python -m uvicorn main:app --reload

Backend will run on:

http://127.0.0.1:8000

Swagger Docs:
 #You can see the backend connected to run exactly do this 

http://127.0.0.1:8000/docs

---

# Frontend Setup (Next.js)

## 1. Open New Terminal

Go to frontend folder:

cd UI/frontend

---

## 2. Install Dependencies

npm install

---

## 3. Run Frontend

npm run dev

Frontend will run on:

http://localhost:3000

---

# Available Frontend Routes

/dashboard
/monitor
/calibration
/settings

Example:

http://localhost:3000/calibration

---

# Calibration APIs

## Existing Summary API


/api/calibrator/run


Used for:

* Samples analyzed
* Avg CPK
* Excellent parameters

---

##  Calibration Workflow APIs

### Fetch latest parameters


/api/calibration/latest


### Fetch calibration ranges


/api/calibration/ranges


### Update parameters


/api/calibration/update


### Apply calibration


/api/calibration/apply


# Important Notes

## Continuous shot sync

The PLC poller stores `completed_through` in `data/shot_sync_state.json`. Keep
that directory on persistent storage and use one scheduler process per feed.
After a restart it resumes from the last completed window. At first startup it
starts at plant midnight; when upgrading an old numeric checkpoint it starts
at midnight on the day that file was last written. Both include an overlap.

`IOT_SHOT_OVERLAP_SECONDS` (default **900**) is how far each poll looks back
for late arrivals. Set it to cover the expected PLC publication delay. Rows
published later than that can still require historical reconciliation.
Changed parts, their parameters, and the prediction job commit together using
the existing migration 008 outbox. Unchanged replays do not enqueue new jobs.

If a window fails, `/api/iot/status` exposes `last_result.shot_sync` as
`incomplete`, the failed page, the last completed timestamp and the error.
The next poll retries automatically. If a single second exceeds the page cap,
the poll stops at that window rather than advancing past unverified data.

* Start backend BEFORE frontend.
* Backend must run on port 8000.
* Frontend expects backend APIs from:


http://127.0.0.1:8000


* Do NOT upload:


venv/
node_modules/
.next/


* Use `requirements.txt` for backend dependency setup.
