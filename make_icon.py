"""Рисует иконку Deflator (пресс: графит и латунь) и сохраняет deflator.ico. Нужен Pillow."""
from PIL import Image, ImageDraw

INK, BRASS, BG = (29, 36, 43, 255), (168, 106, 30, 255), (233, 236, 238, 255)


def draw(size: int) -> Image.Image:
    k = size / 46
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((0, 0, size - 1, size - 1), radius=int(7 * k), fill=BG)
    ox = 0
    d.rectangle((19 * k, 3 * k, 27 * k, 12 * k), fill=INK)          # шток
    d.rectangle((6 * k, 11 * k, 40 * k, 17 * k), fill=INK)          # верхняя плита
    d.rectangle((12 * k, 17 * k, 34 * k, 38 * k), fill=BRASS)       # сжимаемый блок
    d.rectangle((6 * k, 38 * k, 40 * k, 43 * k), fill=INK)          # нижняя плита
    return im


if __name__ == "__main__":
    base = draw(256)
    base.save("deflator.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("deflator.ico")
