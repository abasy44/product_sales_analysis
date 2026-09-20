import os
from fastapi import FastAPI, Request, Response, HTTPException
import uvicorn

app = FastAPI(title="Pharmacy WhatsApp Webhook")

# اختر أي كلمة سر معقدة من عندك للتحقق من Webhook
VERIFY_TOKEN = os.getenv("VERIFY_TOKEN", "my_pharmacy_secret_token_123")

@app.get("/")
def home():
    return {"status": "running", "message": "Pharmacy Webhook is live!"}

# 1. خطوة التأكيد التي تطلبها شركة Meta عند الربط
@app.get("/webhook")
async def verify_webhook(request: Request):
    params = request.query_params
    mode = params.get("hub.mode")
    token = params.get("hub.verify_token")
    challenge = params.get("hub.challenge")

    if mode and token:
        if mode == "subscribe" and token == VERIFY_TOKEN:
            print("WEBHOOK_VERIFIED")
            return Response(content=challenge, status_code=200)
        else:
            raise HTTPException(status_code=403, detail="Verification failed")
    raise HTTPException(status_code=400, detail="Missing parameters")

# 2. استقبال الرسائل القادمة من واتساب في الخلفية
@app.post("/webhook")
async def receive_whatsapp_message(request: Request):
    data = await request.json()
    
    try:
        # التأكد من أن الحدث يحتوي على رسالة قادمة
        entry = data.get("entry", [])[0]
        changes = entry.get("changes", [])[0]
        value = changes.get("value", {})
        messages = value.get("messages", [])

        if messages:
            msg = messages[0]
            customer_phone = msg.get("from")  # رقم هاتف العميل
            message_type = msg.get("type")    # نوع الرسالة (text أو image)

            if message_type == "text":
                text_content = msg.get("text", {}).get("body")
                print(f"📩 رسالة جديدة من {customer_phone}: {text_content}")
                # هنا بنحفظ البيانات في قاعدة البيانات لتقرأها لوحة Streamlit

            elif message_type == "image":
                image_id = msg.get("image", {}).get("id")
                caption = msg.get("image", {}).get("caption", "")
                print(f"📸 صورة روشتة من {customer_phone} - Image ID: {image_id}")
                # هنا بنحفظ رابط/معرف الروشتة لتظهر في Streamlit

    except Exception as e:
        print(f"Error processing webhook: {e}")

    return {"status": "success"}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
