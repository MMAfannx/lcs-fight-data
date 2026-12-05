"""Writes ad_dial.json to Firestore meta/adConfig (the app's ad dial).
Only the known fields are written, with their types checked."""
import json
import os

FIELDS = {"bannerOn": bool, "inlineEvery": int, "inlineMax": int, "endAd": bool,
          "interstitialOn": bool, "interstitialGapMin": int, "interstitialPerDay": int,
          "firstAdHours": int, "maxClicksPerDay": int, "clickCooldownHours": int, "statsOn": bool}

import firebase_admin
from firebase_admin import credentials, firestore

dial = json.load(open("ad_dial.json"))
out = {}
for k, t in FIELDS.items():
    if k in dial:
        v = dial[k]
        if type(v) is not t:
            raise SystemExit(f"{k} must be {t.__name__}, got {v!r}")
        out[k] = v
firebase_admin.initialize_app(credentials.Certificate(json.loads(os.environ["FIREBASE_SERVICE_ACCOUNT"])))
db = firestore.client()
db.collection("meta").document("adConfig").set(out)  # replaces the whole dial
print("meta/adConfig now:", db.collection("meta").document("adConfig").get().to_dict())
