# Faqit server

FastAPI + MongoDB. Collects the questions every Faqit install generates into one shared
bank, and counts how many devices are using the app.

No Docker — deploy straight to Railway.

```
faqit-server/
├── app/
│   ├── main.py       routes
│   ├── models.py     Pydantic request/response models
│   ├── db.py         Motor (async Mongo) + indexes
│   └── security.py   API key + per-device rate limits
├── requirements.txt
├── Procfile          uvicorn app.main:app --host 0.0.0.0 --port $PORT
└── runtime.txt       python-3.12
```

## Deploy to Railway

1. **New Project → Deploy from GitHub repo**, pointing at this folder.
   Railway detects Python, installs `requirements.txt`, and runs the `Procfile`.

2. **Add a MongoDB database** (`+ New → Database → MongoDB`). Railway injects a
   connection string; map it to `MONGO_URL` under your service's *Variables*, or paste
   a MongoDB Atlas SRV string instead.

3. **Set the variables:**

   | Variable | Value |
   |---|---|
   | `FAQIT_ADMIN_KEY` | yours. Required to read anything. Never goes in the app |
   | `FAQIT_PUSH_KEY` | ships in the APK. Write-only |
   | `MONGO_URL` | Atlas SRV string, password URL-encoded |
   | `MONGO_DB` | `faqit` |

   **Atlas → Network Access → add `0.0.0.0/0`.** Railway has no static egress IPs, so
   an allowlist cannot work; the DB password and the key split are the protection.

   `PORT` is set by Railway; don't override it.

4. **Generate both keys:**

   ```bash
   python3 -c "import secrets; print('ADMIN', secrets.token_urlsafe(32))"
   python3 -c "import secrets; print('PUSH  pk_' + secrets.token_urlsafe(24))"
   ```

   The `pk_` prefix is a note to yourself: if you spot that string in a log or a paste,
   you know immediately which key it is and that it is the harmless one.

5. Paste the deployment URL and the **push** key into the app:
   **Menu → Name & sharing**. Keep the admin key out of the app entirely.

## Two keys, because they have different exposure

The push key **ships inside every APK**, and an APK is not a safe place for a secret —
`strings` on the dex finds it in seconds, even on a minified release build. So it is
treated as public and scoped to writes only.

| | push key | admin key |
|---|---|---|
| `POST /users/register` | ✅ | ✅ |
| `POST /sync/check` | ✅ | ✅ |
| `POST /sync/push` | ✅ | ✅ |
| `GET /users` | ❌ | ✅ |
| `GET /questions` | ❌ | ✅ |
| `GET /stats` | ❌ | ✅ |

If the push key leaks, the worst case is junk questions: prune them and rotate that key.
Your bank, your user list and your stats stay unreadable. The admin key never leaves
your machine, so it never needs rotating.

Both unset returns **503** rather than serving openly — a misconfigured deploy should
fail loudly, not accept anonymous writes.

## Endpoints

| Method | Path | |
|---|---|---|
| `GET` | `/health` | open, for Railway's healthcheck |
| `POST` | `/users/register` | device id + username + coarse device info |
| `GET` | `/users` | devices, most recently active first |
| `POST` | `/sync/check` | "here are my fingerprints — which are you missing?" |
| `POST` | `/sync/push` | question bodies for **only** those |
| `GET` | `/questions` | filter by `tags`, `topic`, `tier`, `faq` |
| `GET` | `/stats` | totals by track and tier |

Everything except `/health` needs `X-API-Key` — the push key for writes, the admin key for reads. Interactive docs at `/docs`.

## Why sync is two steps

The obvious design uploads everything and lets the server de-duplicate. That grows with
the device's history and mostly re-sends what the server already holds.

Instead the device asks first, with hashes:

```
POST /sync/check   { "fingerprints": ["a1b2…", …] }
     → { "up_to_date": false, "held": 62, "missing": ["c3d4…", …] }

POST /sync/push    { "questions": [ …only the missing ones… ] }
```

For 8 questions that's **~64 bytes** on the check versus **~7,200** to upload the bodies
blind. It also means the check reveals no question content — a fingerprint is a hash.

## Counting devices

`_id` on the `users` collection is the device id, so re-registering updates rather than
inserting. Names **accumulate** rather than overwrite:

```json
{
  "_id": "a1b2c3d4e5f6a7b8",
  "username": "Anurag",
  "usernames": ["anu", "Anurag B", "Anurag"],
  "sessions": 14,
  "manufacturer": "vivo",
  "model": "I2219",
  "android": "16",
  "first_seen": "2026-08-11T00:12Z",
  "last_seen":  "2026-09-02T19:40Z"
}
```

One device that reinstalled under three names is **one row**, and `/users` returns
`total_devices` rather than a count of registrations.

The id is Android's `ANDROID_ID`: it survives reinstalling, which is what makes the
above work, and it is scoped to the app's signing key so no other developer sees the
same value. Known limits, accepted deliberately — a factory reset or a second user
profile counts as a new device, and **changing the app's signing key resets every id**.
Fine for measuring adoption; not an exact headcount.

## Rate limiting

In-memory sliding windows, keyed by `X-Device-Id` and falling back to client IP.

| Bucket | Default | Env |
|---|---|---|
| General | 60 req / 60s | `RATE_MAX_REQUESTS`, `RATE_WINDOW_SECONDS` |
| Pushes | 120 req / hour | `PUSH_MAX_REQUESTS`, `PUSH_WINDOW_SECONDS` |

Pushes get a separate, tighter budget because they are the expensive path.

**Scaling caveat:** the counters live in the process. One Railway instance is fine; two
would each enforce the limit separately, so the effective limit doubles. Move the
buckets to Redis before scaling out.

## Duplicates are tolerated, not rejected

`_id` on `questions` is the question's fingerprint, so a repeat is a no-op upsert. Two
devices can legitimately generate the same question, and a client retrying after a
dropped connection must not fail. `bulk_write(ordered=False)` means one bad document
doesn't discard the rest of the batch.

## Local run

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
export FAQIT_ADMIN_KEY=dev-admin FAQIT_PUSH_KEY=pk_dev
export MONGO_URL=mongodb://localhost:27017
uvicorn app.main:app --reload
```

Needs a Mongo on `localhost:27017`.
