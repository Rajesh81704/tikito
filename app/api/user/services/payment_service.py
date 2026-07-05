import os
import hmac
import hashlib
import razorpay
from dotenv import load_dotenv
from sqlalchemy import text
from app.core.connectdb import get_connection

load_dotenv()

RAZORPAY_KEY_ID = os.getenv("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = os.getenv("RAZORPAY_KEY_SECRET")
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", RAZORPAY_KEY_SECRET)

client = razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))


def create_order(booking_ids: list[str], callback_url: str = None) -> dict:
    """Create a single consolidated Razorpay order for one or more bookings."""
    conn = get_connection()
    try:
        if not booking_ids:
            raise Exception("No booking IDs provided")

        # Build parameterised IN clause
        placeholders = ", ".join([f":bid_{i}" for i in range(len(booking_ids))])
        params = {f"bid_{i}": bid for i, bid in enumerate(booking_ids)}

        bookings = conn.execute(
            text(f"""
                SELECT b.booking_id, s.price
                FROM bookings b
                JOIN turf_slots s ON s.slot_id = b.slot_id
                WHERE b.booking_id IN ({placeholders})
            """),
            params
        ).fetchall()

        if not bookings:
            raise Exception("No bookings found")

        if len(bookings) != len(booking_ids):
            raise Exception("One or more bookings not found")

        # Sum all slot prices into one consolidated amount
        total_amount_paise = int(sum(float(b.price) for b in bookings) * 100)

        # Use a comma-joined receipt (truncated to 40 chars for Razorpay limit)
        receipt = ",".join(booking_ids)[:40]

        order = client.order.create({
            "amount": total_amount_paise,
            "currency": "INR",
            "receipt": receipt,
            "payment_capture": 1
        })

        # Stamp every booking with the same Razorpay order ID
        for bid in booking_ids:
            conn.execute(
                text("UPDATE bookings SET razorpay_order_id = :order_id WHERE booking_id = :booking_id"),
                {"order_id": order["id"], "booking_id": bid}
            )
        conn.commit()

        result = {
            "order_id": order["id"],
            "amount": total_amount_paise,
            "currency": "INR",
            # Return all booking IDs so the client can pass them back at verify time
            "booking_ids": booking_ids,
            "key": RAZORPAY_KEY_ID,
        }

        if callback_url:
            result["callback_url"] = callback_url

        return result
    finally:
        conn.close()


def verify_payment(data: dict) -> dict:
    """Verify Razorpay signature and confirm ALL bookings that share the order ID."""
    booking_ids        = data.get("booking_ids", [])
    razorpay_order_id  = data.get("razorpay_order_id")
    razorpay_payment_id = data.get("razorpay_payment_id")
    razorpay_signature = data.get("razorpay_signature")

    print(f"[PAYMENT VERIFY] booking_ids={booking_ids}")
    print(f"[PAYMENT VERIFY] order_id={razorpay_order_id}")
    print(f"[PAYMENT VERIFY] payment_id={razorpay_payment_id}")
    print(f"[PAYMENT VERIFY] signature={razorpay_signature}")

    msg = f"{razorpay_order_id}|{razorpay_payment_id}"
    expected = hmac.new(
        RAZORPAY_KEY_SECRET.encode(),
        msg.encode(),
        hashlib.sha256
    ).hexdigest()

    print(f"[PAYMENT VERIFY] expected_sig={expected}")
    print(f"[PAYMENT VERIFY] sig_match={expected == razorpay_signature}")

    if expected != razorpay_signature:
        print(f"[PAYMENT VERIFY] SIGNATURE MISMATCH - REJECTING")
        raise Exception("Invalid payment signature")

    print(f"[PAYMENT VERIFY] SIGNATURE VALID - CONFIRMING ALL BOOKINGS FOR ORDER {razorpay_order_id}")

    conn = get_connection()
    try:
        # Confirm every booking that belongs to this Razorpay order
        conn.execute(
            text("""
                UPDATE bookings
                SET razorpay_payment_id = :payment_id,
                    payment_status      = 'PAID',
                    booking_status      = 'CONFIRMED',
                    is_available        = false
                WHERE razorpay_order_id = :order_id
            """),
            {"payment_id": razorpay_payment_id, "order_id": razorpay_order_id}
        )
        conn.commit()
        print(f"[PAYMENT VERIFY] ALL BOOKINGS FOR ORDER {razorpay_order_id} CONFIRMED")
        return {
            "message": "Payment verified and all bookings confirmed",
            "booking_ids": booking_ids,
            "razorpay_order_id": razorpay_order_id,
        }
    except Exception as e:
        conn.rollback()
        raise e
    finally:
        conn.close()


def handle_webhook(payload: bytes, signature: str) -> dict:
    """Handle Razorpay webhook events (payment.captured, payment.failed).
    Uses timing-safe comparison to prevent timing attacks.
    """
    expected = hmac.new(
        RAZORPAY_WEBHOOK_SECRET.encode(),
        payload,
        hashlib.sha256
    ).hexdigest()

    # Timing-safe comparison (prevents timing attacks)
    if not hmac.compare_digest(expected, signature):
        raise Exception("Invalid webhook signature")

    import json
    event = json.loads(payload)
    event_type = event.get("event")

    if event_type == "payment.captured":
        payment = event["payload"]["payment"]["entity"]
        order_id = payment.get("order_id")
        payment_id = payment.get("id")

        conn = get_connection()
        try:
            conn.execute(
                text("""
                    UPDATE bookings
                    SET razorpay_payment_id = :payment_id,
                        payment_status = 'PAID',
                        booking_status = 'CONFIRMED',
                        is_available = false
                    WHERE razorpay_order_id = :order_id
                """),
                {"payment_id": payment_id, "order_id": order_id}
            )
            conn.commit()
            return {"status": "ok", "event": event_type}
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    elif event_type == "payment.failed":
        payment = event["payload"]["payment"]["entity"]
        order_id = payment.get("order_id")

        conn = get_connection()
        try:
            conn.execute(
                text("""
                    UPDATE bookings
                    SET payment_status = 'FAILED'
                    WHERE razorpay_order_id = :order_id
                """),
                {"order_id": order_id}
            )
            conn.commit()
            return {"status": "ok", "event": event_type}
        except Exception as e:
            conn.rollback()
            raise e
        finally:
            conn.close()

    return {"status": "ignored", "event": event_type}
