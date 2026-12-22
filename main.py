import base64
import io
import os
import uuid

import requests
from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from PIL import Image, ImageFilter, ImageOps

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_SERVICE_KEY = os.environ["SUPABASE_SERVICE_KEY"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = "gemini-3.1-flash-image"

GEMINI_PROMPT = (
    "Enhance this product photo of a printer toner/ink cartridge or printer "
    "part for an e-commerce listing. Requirements: pure white background "
    "(RGB 255,255,255), the product centered and occupying approximately "
    "95% of the frame, sharp focus, no pixelation, no added text or "
    "watermarks, preserve the real product colors and proportions exactly. "
    "Output the image as a square 1200x1200 image."
)

app = FastAPI()
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# El modelo que quita fondos ocupa cerca de 1 GB de memoria. Se carga recien
# cuando alguien pide /mejorar/python (no al arrancar): asi el servicio parte
# rapido al despertar y subir fotos o usar Gemini no ocupa esa memoria.
_rembg_session = None


def quitar_fondo(img):
    global _rembg_session
    from rembg import remove, new_session

    if _rembg_session is None:
        _rembg_session = new_session("u2net")
    return remove(img, session=_rembg_session)


class MejorarRequest(BaseModel):
    sku: str | None = None
    url_original: str


def descargar_imagen(url: str) -> bytes:
    r = requests.get(url, timeout=20)
    r.raise_for_status()
    return r.content


def subir_a_storage(contenido: bytes, carpeta: str, ext: str = ".jpg", content_type: str = "image/jpeg") -> str:
    nombre = f"{carpeta}/{uuid.uuid4()}{ext}"
    r = requests.post(
        f"{SUPABASE_URL}/storage/v1/object/imagenes-publicador/{nombre}",
        headers={
            "apikey": SUPABASE_SERVICE_KEY,
            "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
            "Content-Type": content_type,
        },
        data=contenido,
        timeout=20,
    )
    r.raise_for_status()
    return f"{SUPABASE_URL}/storage/v1/object/public/imagenes-publicador/{nombre}"


def registrar(sku, url_original, metodo, estado, url_resultado, error) -> int:
    r = requests.post(
        f"{SUPABASE_URL}/rest/v1/rpc/imagen_publicador_registrar",
        headers={
            "apikey": SUPABASE_SERVICE_KEY,
            "Authorization": f"Bearer {SUPABASE_SERVICE_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "sku_param": sku,
            "url_original_param": url_original,
            "metodo_param": metodo,
            "estado_param": estado,
            "url_resultado_param": url_resultado,
            "error_param": error,
        },
        timeout=20,
    )
    r.raise_for_status()
    return r.json()


def trim_y_centrar(img: Image.Image, target: int = 1200, fill: float = 0.95) -> Image.Image:
    w, h = img.size
    inner = int(round(target * fill))
    scale = min(inner / float(w), inner / float(h))
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))
    img_resized = img.resize((new_w, new_h), Image.LANCZOS)

    canvas = Image.new("RGB", (target, target), (255, 255, 255))
    off_x = (target - new_w) // 2
    off_y = (target - new_h) // 2
    if img_resized.mode == "RGBA":
        canvas.paste(img_resized, (off_x, off_y), img_resized)
    else:
        canvas.paste(img_resized, (off_x, off_y))
    return canvas


def mejorar_con_python(contenido: bytes) -> bytes:
    img = Image.open(io.BytesIO(contenido))
    img = ImageOps.exif_transpose(img)

    sin_fondo = quitar_fondo(img)
    bbox = sin_fondo.getbbox()
    if bbox is not None:
        sin_fondo = sin_fondo.crop(bbox)

    rgb = sin_fondo.convert("RGB").filter(ImageFilter.MedianFilter(size=3))
    rgb = rgb.filter(ImageFilter.UnsharpMask(radius=1.5, percent=150, threshold=3))
    if sin_fondo.mode == "RGBA":
        rgb.putalpha(sin_fondo.split()[3])
        sin_fondo = rgb.convert("RGBA")
    else:
        sin_fondo = rgb

    final = trim_y_centrar(sin_fondo)
    buf = io.BytesIO()
    final.save(buf, "JPEG", quality=95, subsampling=0)
    return buf.getvalue()


def mejorar_con_gemini(contenido: bytes) -> bytes:
    b64 = base64.b64encode(contenido).decode()
    resp = requests.post(
        f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
        params={"key": GEMINI_API_KEY},
        json={
            "contents": [{
                "parts": [
                    {"text": GEMINI_PROMPT},
                    {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                ]
            }]
        },
        timeout=60,
    )
    resp.raise_for_status()
    data = resp.json()
    partes = data["candidates"][0]["content"]["parts"]
    for parte in partes:
        inline = parte.get("inline_data") or parte.get("inlineData")
        if inline and inline.get("data"):
            return base64.b64decode(inline["data"])
    raise RuntimeError("Gemini no devolvió ninguna imagen en la respuesta")


@app.post("/subir")
async def endpoint_subir(archivo: UploadFile = File(...)):
    try:
        contenido = await archivo.read()
        ext = os.path.splitext(archivo.filename or "")[1].lower() or ".jpg"
        url = subir_a_storage(contenido, "originales", ext, archivo.content_type or "image/jpeg")
        return {"url": url}
    except requests.exceptions.HTTPError as e:
        raise HTTPException(status_code=500, detail=f"Supabase Storage respondió: {e.response.status_code} {e.response.text}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")


@app.post("/mejorar/python")
def endpoint_python(body: MejorarRequest):
    try:
        original = descargar_imagen(body.url_original)
        resultado = mejorar_con_python(original)
        url_resultado = subir_a_storage(resultado, "python")
        id_registro = registrar(body.sku, body.url_original, "python", "listo", url_resultado, None)
        return {"id": id_registro, "url_resultado": url_resultado, "estado": "listo"}
    except Exception as e:
        registrar(body.sku, body.url_original, "python", "error", None, str(e))
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/mejorar/gemini")
def endpoint_gemini(body: MejorarRequest):
    try:
        original = descargar_imagen(body.url_original)
        resultado = mejorar_con_gemini(original)
        url_resultado = subir_a_storage(resultado, "gemini")
        id_registro = registrar(body.sku, body.url_original, "gemini", "listo", url_resultado, None)
        return {"id": id_registro, "url_resultado": url_resultado, "estado": "listo"}
    except Exception as e:
        registrar(body.sku, body.url_original, "gemini", "error", None, str(e))
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/health")
def health():
    return {"ok": True}
