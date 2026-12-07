import random
from picographics import PEN_RGB888
from picovision import PicoVision

WIDTH = 320
HEIGHT = 240
NUM_FLAKES = 100

display = PicoVision(PEN_RGB888, WIDTH, HEIGHT)

# 1. Pre-create the dark blue vertical gradient (one pen per scanline)
sky_pens = []
for y in range(HEIGHT):
    t = y / (HEIGHT - 1)
    r = round(2 + 12 * t)
    g = round(6 + 28 * t)
    b = round(24 + 62 * t)
    sky_pens.append(display.create_pen(r, g, b))

# Precompute contiguous same-color sky bands so erases merge rows into single rectangles
band_end = [0] * HEIGHT
y = HEIGHT - 1
while y >= 0:
    if y < HEIGHT - 1 and sky_pens[y] == sky_pens[y + 1]:
        band_end[y] = band_end[y + 1]
    else:
        band_end[y] = y
    y -= 1

# Draw the full sky ONCE into BOTH front and back buffers
for _ in range(2):
    row = 0
    while row < HEIGHT:
        b_end = band_end[row]
        display.set_pen(sky_pens[row])
        display.rectangle(0, row, WIDTH, b_end - row + 1)
        row = b_end + 1
    display.update()

# 2. Pre-create outer halo and bright core pens for batched 2-pass snowflake drawing
OUTER_PEN = display.create_pen(175, 212, 255)
INNER_PEN = display.create_pen(255, 255, 255)


def main():
    # Bind hot methods and constants as locals (much faster in MicroPython)
    set_pen = display.set_pen
    rect = display.rectangle
    circle = display.circle
    pixel = display.pixel
    update_display = display.update
    randint = random.randint

    w = WIDTH
    h = HEIGHT
    n = NUM_FLAKES
    pens = sky_pens
    bands = band_end
    outer_pen = OUTER_PEN
    inner_pen = INNER_PEN

    # Parallel arrays with fixed-point Y (scaled by 256) — zero floats or allocations per frame
    fx = [0] * n
    fy = [0] * n
    fr = [0] * n
    fspeed = [0] * n

    # Per-buffer history of last drawn (x, y, radius) for double-buffered erasing
    px = [[0] * n, [0] * n]
    py = [[-100] * n, [-100] * n]
    pr = [[0] * n, [0] * n]

    for i in range(n):
        r = randint(2, 5)
        fx[i] = randint(0, w - 1)
        fy[i] = randint(0, (h - 1) << 8)
        fr[i] = r
        fspeed[i] = 230 + (r << 6) + randint(0, 77)

    buf = 0
    while True:
        px_b = px[buf]
        py_b = py[buf]
        pr_b = pr[buf]

        # 1. Advance positions and erase only the exposed top portion of each old flake
        for i in range(n):
            y_fp = fy[i] + fspeed[i]
            r = fr[i]
            cy = y_fp >> 8
            if cy - r > h:
                r = randint(2, 5)
                fx[i] = randint(0, w - 1)
                y_fp = randint(-20 << 8, -6 << 8)
                cy = y_fp >> 8
                fr[i] = r
                fspeed[i] = 230 + (r << 6) + randint(0, 77)
            fy[i] = y_fp

            oy = py_b[i]
            orad = pr_b[i]
            if oy + orad >= 0 and oy - orad < h:
                ox = px_b[i]
                y_start = oy - orad
                if y_start < 0:
                    y_start = 0

                y_end = oy + orad
                # Bottom half of the old circle will be completely overwritten by the new circle
                if ox == fx[i] and r >= orad and cy >= oy:
                    mid = (oy + cy - 1) >> 1
                    if mid < y_end:
                        y_end = mid
                if y_end >= h:
                    y_end = h - 1

                if y_start <= y_end:
                    x_start = ox - orad
                    if x_start < 0:
                        x_start = 0
                    x_end = ox + orad
                    if x_end >= w:
                        x_end = w - 1
                    span_w = x_end - x_start + 1

                    row = y_start
                    while row <= y_end:
                        b_end = bands[row]
                        if b_end > y_end:
                            b_end = y_end
                        set_pen(pens[row])
                        rect(x_start, row, span_w, b_end - row + 1)
                        row = b_end + 1

        # 2. Draw all outer halos with a single set_pen() call
        set_pen(outer_pen)
        for i in range(n):
            cx = fx[i]
            cy = fy[i] >> 8
            r = fr[i]
            px_b[i] = cx
            py_b[i] = cy
            pr_b[i] = r
            if cy + r >= 0 and cy - r < h:
                circle(cx, cy, r)

        # 3. Draw all bright cores with a single set_pen() call
        set_pen(inner_pen)
        for i in range(n):
            cy = py_b[i]
            r = pr_b[i]
            if cy + r >= 0 and cy - r < h:
                cx = px_b[i]
                if r <= 2:
                    pixel(cx, cy)
                else:
                    circle(cx, cy, r - 2)

        update_display()
        buf ^= 1


main()
