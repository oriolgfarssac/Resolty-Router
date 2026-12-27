"""Images created with the provider's own image model, for a message that asks for one.

OpenAI: the reply offers only the Responses `image_generation` tool (gpt-image-2.6-flare), limited to the quoted
number of images, and the model decides whether to use it. Images are billed from `tool_usage.image_gen`.
Google: Gemini chat models cannot draw, so the reply is written by Google's image model, which returns
text and images. It is billed from that call's `usageMetadata`: image tokens at the image output rate,
text and thinking at the image model's text output rate, and the prompt at its input rate.

Every image reaches the App as WebP, at most 1 MiB. Usage that does not account for the images is never
priced by guess: the reply settles through founder reconciliation.
"""

import base64
import binascii
import io

from PIL import Image

import generated_files

# The image model the tool uses. Its token rates are the model's image_* prices in models.json, which are the same
# for gpt-image-2.6 as for gpt-image-2 ($5 text input, $8 image input, $30 image output per 1M). Flare is OpenAI's
# fast option for generation; gpt-image-2 is deprecated and shuts down on 2027-02-10.
MODEL = "gpt-image-2.6-flare"
QUALITY = "medium"
# WebP keeps medium images well under the 1 MiB file limit and supports transparency.
FORMAT = "webp"
COMPRESSION = 90
MAX_IMAGES = 3

# Reservation bounds for one image. OpenAI publishes rates, not token counts, for its image models, so these
# are deliberately above gpt-image-2's published per-image prices (high quality at 1024x1024 is about $0.21, or
# 7,000 output tokens). A reply that still costs more is held for founder reconciliation, never guessed.
TEXT_INPUT_BOUND = 4_000
# Image input tokens per image the user attached, read again by every image call that edits them.
IMAGE_INPUT_BOUND = 8_000
OUTPUT_BOUND = 8_000
# Each image call returns to the model, which reads the call's result before writing its reply.
RESULT_TOKENS = 2_000

INSTRUCTIONS = ("You can create images with the image generation tool. When the user asks for an image, create it; "
                "when they attached an image and ask to change it, edit that image. If they are not asking for an "
                "image, answer normally without the tool. Create more than one image only when they ask for several. "
                "Images are attached to your reply, so describe them in a sentence or two and do not include links "
                "or image data.")


# Google's image model for Gemini chats: Nano Banana 2 Lite, 1K images only (1,120 image tokens at $30 per 1M),
# input $0.25 and text and thinking $1.50 per 1M. It accepts text, images, video and PDF and writes at most
# 4,096 output tokens.
GOOGLE_MODEL = "gemini-3.1-flash-lite-image"
# Reservation bounds for one Google reply: image tokens per image, and text plus thinking tokens (the model's
# whole output limit). A reply that costs more than its hold settles through reconciliation.
GOOGLE_IMAGE_TOKENS = 2_000
GOOGLE_TEXT_BOUND = 4_096
# Pixel limit for a provider image the Router converts, well above Google's 4K output.
MAX_PIXELS = 4096 * 4096


def supported(model):
    return model.image_generation


def tool():
    return {"type": "image_generation", "model": MODEL, "quality": QUALITY, "size": "auto",
            "output_format": FORMAT, "output_compression": COMPRESSION, "partial_images": 0}


def cost_bound(rates, images, input_images):
    """The most the image calls of one reply can cost: `images` calls, each reading `input_images` images."""
    per_image = (TEXT_INPUT_BOUND * rates["image_text_input"] + input_images * IMAGE_INPUT_BOUND * rates["image_input"]
                 + OUTPUT_BOUND * rates["image_output"])
    return images * per_image


def google_bound(rates, tokens, images):
    """The most one Google image reply can cost, in per-million units: the prompt, text, and `images` images."""
    return (tokens * max(rates["image_text_input"], rates["image_input"]) + GOOGLE_TEXT_BOUND * rates["image_text_output"]
            + images * GOOGLE_IMAGE_TOKENS * rates["image_output"])


def input_images(body):
    """How many images the request carries, all of which an edit may read."""
    return sum(1 for message in body["messages"] if isinstance(message["content"], list)
               for part in message["content"] if part.get("type") == "image_url")


def to_webp(content):
    """A PNG or JPEG from the provider as WebP within the file limit, or None when it is not a valid image."""
    try:
        with Image.open(io.BytesIO(content)) as image:
            if image.format not in {"PNG", "JPEG", "WEBP"} or image.width * image.height > MAX_PIXELS:
                return None
            image.load()
            alpha = image.mode in {"RGBA", "LA", "PA"} or (image.mode == "P" and "transparency" in image.info)
            image = image.convert("RGBA" if alpha else "RGB")
            for quality in (COMPRESSION, 80, 65):
                out = io.BytesIO()
                image.save(out, "WEBP", quality=quality, method=4)
                if out.tell() <= generated_files.MAX_FILE_BYTES:
                    return out.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    return None


def artifact(index, data, kind):
    """A finished image as a WebP file for the App, or None when it is not a valid image.

    `kind` is "webp" for OpenAI's tool output, or the MIME type Google reports, which is converted to WebP.
    """
    if not isinstance(data, str) or kind not in {FORMAT, "image/png", "image/jpeg", "image/webp"}:
        return None
    try:
        content = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return None
    if kind != FORMAT:
        content = to_webp(content) if content else None
        if content is None:
            return None
    # A WebP file is a RIFF container whose form type is WEBP.
    if not 0 < len(content) <= generated_files.MAX_FILE_BYTES or content[:4] != b"RIFF" or content[8:12] != b"WEBP":
        return None
    name = "generated-image.webp" if index == 0 else f"generated-image-{index + 1}.webp"
    return {"name": name, "mime": "image/webp", "size": len(content), "base64": base64.b64encode(content).decode("ascii")}
