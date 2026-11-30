# Deploying the UI to Streamlit Community Cloud

A free host for showing the proof of concept. It runs the officer UI only (no REST API). **It is not
a place for real tender documents**: there are no user accounts, only one shared passcode.

## Steps

1. Sign in at <https://share.streamlit.io> with the GitHub account that owns the repository.
2. **Create app**, deploy from GitHub: repository `Fazil-24/TenderLens`, branch `main`, main file
   path `streamlit_app.py`.
3. Open **Advanced settings**: choose Python **3.12** and paste the secrets below, with your own key
   and a long passcode.
4. **Deploy**. The first build installs Tesseract and the Python packages and takes several minutes.
5. Open the app, enter the passcode, choose **Load the demo tender** in the sidebar, then **Run the
   evaluation** on the Upload page.

## Secrets

```toml
GOOGLE_API_KEY = "your Gemini key"
TENDERLENS_UI_PASSCODE = "a long passcode of your choosing"
TENDERLENS_OFFLINE = "0"
TENDERLENS_BATCH_JUDGMENTS = "1"
TENDERLENS_PROVIDER_CHAIN = '["gemini:gemini-3.1-flash-lite","gemini:gemini-flash-latest"]'
TENDERLENS_LLM_MAX_CALLS_PER_MINUTE = "8"
TENDERLENS_OCR_WORKERS = "2"
```

Secrets are entered on the host only; never commit them. With a key set and no passcode, the app
refuses to start. For a keyless public demo, set no secrets at all: the app then runs the rule-based
stand-in, whose scores are poor.

## What to expect

- **Data does not persist.** The database, uploads and PII vault sit on the app's local disk and are
  lost when the app restarts or is redeployed. Load the demo tender again after that.
- **Everyone with the passcode shares one workspace** and one daily model quota.
- **The demo documents are generated on the host** with a different font from a Windows machine, so
  OCR results on the scanned Arabic bid can differ from the numbers in [EVALS.md](EVALS.md).
- **Limits.** Free apps have limited memory and sleep when unused; reading the scan is the slowest and
  heaviest step.
