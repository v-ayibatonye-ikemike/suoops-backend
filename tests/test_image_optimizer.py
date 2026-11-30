from io import BytesIO

import pytest
from PIL import Image

from app.utils.image_optimizer import optimize_for_storefront


@pytest.mark.parametrize(
    ("mode", "color"),
    [("RGB", (255, 0, 0)), ("RGBA", (255, 0, 0, 128))],
)
def test_storefront_images_convert_to_webp_and_preserve_transparency(mode, color):
    source = BytesIO()
    Image.new(mode, (1024, 512), color).save(source, format="PNG")

    content, content_type = optimize_for_storefront(
        source.getvalue(), "image/png", max_side=256
    )

    assert content_type == "image/webp"
    with Image.open(BytesIO(content)) as optimized:
        assert optimized.format == "WEBP"
        assert optimized.size == (256, 128)
        assert optimized.mode == mode
        if mode == "RGBA":
            assert optimized.getpixel((0, 0))[3] == 128
