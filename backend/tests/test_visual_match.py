from io import BytesIO
from random import Random

import pytest
from PIL import Image, ImageDraw

from app import web_images


def photo(seed):
    random = Random(seed)
    image = Image.new('RGB', (660, 440), '#7992a9')
    draw = ImageDraw.Draw(image)
    draw.polygon([(0, 380), (132, 120), (360, 20), (600, 385)], fill='#435968')
    draw.rectangle((0, 340, 660, 440), fill='#757080')
    for _ in range(700):
        x, y = random.randrange(660), random.randrange(440)
        size = random.randrange(5, 30)
        shade = tuple(random.randrange(24, 185) for _ in range(3))
        draw.ellipse((x, y, x + size, y + size), fill=shade)
    return image


def encoded(image, quality):
    file = BytesIO()
    image.save(file, 'JPEG', quality=quality)
    return web_images._image(file.getvalue())


@pytest.mark.parametrize('transform', [
    lambda image: image,
    lambda image: image.resize((330, 220)),
    lambda image: image.crop((145, 35, 615, 385)).resize((375, 280)),
])
def test_compression_resizing_and_crop_verify_the_same_photo(transform):
    image = photo(12)
    original = encoded(image, 95)
    copy = encoded(transform(image), 62)
    asset = {'sha256': copy['sha256'], 'phash': f"{copy['phash']:016x}",
             'width': copy['size'][0], 'height': copy['size'][1]}
    match = web_images._match(asset, original, copy['sample'], copy['visual'])
    assert match and match[1] == 'transformed'


def test_visual_similarity_alone_does_not_match_a_different_photo():
    original = encoded(photo(12), 90)
    other = encoded(photo(13), 90)
    asset = {'sha256': other['sha256'], 'phash': f"{other['phash']:016x}",
             'width': other['size'][0], 'height': other['size'][1]}
    match = web_images._match(asset, original, other['sample'], other['visual'])
    assert not match or match[1] == 'similar'


def test_report_thumbnail_is_not_used_for_geometric_verification():
    report = BytesIO()
    Image.new('RGB', (640, 400), 'red').save(report, 'JPEG')
    original = BytesIO()
    Image.new('RGB', (1000, 660), 'blue').save(original, 'PNG')
    sample, geometry = web_images.source_visual({'sha256': 'image'}, {'image': report.getvalue()})
    assert sample.getpixel((10, 10))[0] > 250 and geometry is None
    asset = {'sha256': 'image', '_comparison_bytes': original.getvalue()}
    sample, geometry = web_images.source_visual(asset, {'image': report.getvalue()})
    assert sample.getpixel((10, 10))[2] > 250 and geometry is not None
