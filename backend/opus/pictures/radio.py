"""Fit a station mark on a square plate without changing its aspect ratio."""

import pyvips


def square(image: pyvips.Image, width: int, theme: str) -> pyvips.Image:
    image = image.colourspace("srgb")
    transparent = image.hasalpha() and image[3].min() < 128
    white = [255, 255, 255]
    if transparent:
        bounds = image[3].find_trim(background=0, threshold=12)
        ink = image[3] > 128
        light = (ink & (image[0:3].colourspace("b-w") < 180)).avg() < ink.avg() * 0.02
        ground = [44, 49, 56] if light else white
        image = image.flatten(background=ground)
    else:
        if image.hasalpha():
            image = image.flatten(background=white)
        bounds = image.find_trim(background=white, threshold=18)
        ground = white
    left, top, w, h = bounds
    if w and h:
        image = image.crop(left, top, w, h)
    span = round(width * (0.90 if max(image.width, image.height) > 2 * min(image.width, image.height) else 0.80))
    image = image.resize(span / max(image.width, image.height))
    plate = image.embed((width - image.width) // 2, (width - image.height) // 2,
                        width, width, extend="background", background=ground)
    if theme == "dark" and ground == white:
        paper = ((plate[0].bandrank([plate[1], plate[2]], index=0) - 190) * (255 / 65)).cast("uchar")
        plate = (plate - paper * [0.13, 0.11, 0.09]).cast("uchar")
    xy = pyvips.Image.xyz(width, width).cast("float")
    radius = width * 0.16
    d = (xy - (width - 1) / 2).abs() - (width / 2 - radius)
    d = (d > 0).ifthenelse(d, 0)
    distance = (d ** 2).bandmean() ** 0.5 * (2 ** 0.5)
    alpha = ((radius + 0.5 - distance) * 255).cast("uchar")
    return plate.bandjoin(alpha)
