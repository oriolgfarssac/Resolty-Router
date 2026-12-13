"""Images the model creates with its provider's own image tool (OpenAI's Responses `image_generation`).

The App turns this on for a message that asks for an image, or to change an attached one. The reply then
offers only the image tool, limited to the number of images the caller's budget covers, and the model
decides whether to use it. Each image is billed from the provider's reported
`tool_usage.image_gen` tokens at the image model's published rates, and sent to the App as a file.
"""

import base64
import binascii

import generated_files

# The image model the tool uses. Its token rates are the model's image_* prices in models.json.
MODEL = "gpt-image-2"
QUALITY = "medium"
# WebP keeps medium images well under the 1 MiB file limit and supports transparency.
FORMAT = "webp"
COMPRESSION = 90
MAX_IMAGES = 3

# Reservation bounds for one image. OpenAI publishes rates, not token counts, for gpt-image-2, so these
# are deliberately above its published per-image prices (high quality at 1024x1024 is about $0.21, or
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


def input_images(body):
    """How many images the request carries, all of which an edit may read."""
    return sum(1 for message in body["messages"] if isinstance(message["content"], list)
               for part in message["content"] if part.get("type") == "image_url")


def artifact(index, data, extension):
    """A finished image as a file for the App, or None when it is not a valid image of the expected format."""
    if not isinstance(data, str) or extension != FORMAT:
        return None
    try:
        content = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return None
    # A WebP file is a RIFF container whose form type is WEBP.
    if not 0 < len(content) <= generated_files.MAX_FILE_BYTES or content[:4] != b"RIFF" or content[8:12] != b"WEBP":
        return None
    name = "generated-image.webp" if index == 0 else f"generated-image-{index + 1}.webp"
    return {"name": name, "mime": "image/webp", "size": len(content), "base64": base64.b64encode(content).decode("ascii")}
