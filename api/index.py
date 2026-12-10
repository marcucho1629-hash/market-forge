from fastapi import FastAPI, HTTPException

app = FastAPI()


@app.get("/")
def health():
    return {"status": "Market Forge online"}


@app.post("/webhook")
def webhook():
    raise HTTPException(410, "Legacy webhook retired")
