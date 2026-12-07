import math
import random
from picographics import PEN_RGB888
from picovision import PicoVision

WIDTH, HEIGHT = 320, 240
display = PicoVision(PEN_RGB888, WIDTH, HEIGHT)

# 1. Pre-create the dark blue vertical gradient palette (one pen per scanline)
sky_pens = []
for y in range(HEIGHT):
    t = y / (HEIGHT - 1)
    r = round(2 + 12 * t)
    g = round(6 + 28 * t)
    b = round(24 + 62 * t)
    sky_pens.append(display.create_pen(r, g, b))

# Draw the full sky ONCE into BOTH front and back buffers
for _ in range(2):
    for y in range(HEIGHT):
        display.set_pen(sky_pens[y])
        display.pixel_span(0, y, WIDTH)
    display.update()

# 2. Pre-create a white-to-pale-blue radial gradient palette for the snowflakes
SNOW_LEVELS = 8
snow_pens = []
for i in range(SNOW_LEVELS):
    t = i / (SNOW_LEVELS - 1)
    r = int(150 + 105 * t)
    g = int(195 + 60 * t)
    b = 255
    snow_pens.append(display.create_pen(r, g, b))


class Snowflake:
    def __init__(self, start_random_y=True):
        # Track the exact (x, y, radius) last drawn into each of the two buffers
        self.drawn = [None, None]
        self.reset(start_random_y)

    def reset(self, random_y=False):
        self.x = random.uniform(0, WIDTH)
        self.y = random.uniform(0, HEIGHT) if random_y else random.uniform(-20, -6)
        self.radius = random.randint(2, 5)
        self.speed_y = 0.9 + (self.radius * 0.25) + random.uniform(0, 0.3)
        # self.drift_phase = random.uniform(0, math.tau)
        # self.drift_speed = random.uniform(0.02, 0.05)
        # self.drift_amp = random.uniform(0.2, 0.6)

    def update(self):
        self.y += self.speed_y
        # self.drift_phase += self.drift_speed
        # self.x += math.sin(self.drift_phase) * self.drift_amp

        # if self.x < -self.radius:
        #     self.x += WIDTH + self.radius * 2
        # elif self.x >= WIDTH + self.radius:
        #     self.x -= WIDTH + self.radius * 2

        if self.y - self.radius > HEIGHT:
            self.reset(random_y=False)

    def erase_old(self, buf):
        # Restore only the exact square where this flake was last drawn on this buffer
        prev = self.drawn[buf]
        if prev is None:
            return

        ox, oy, r = prev
        y_start = max(0, oy - r)
        y_end = min(HEIGHT - 1, oy + r)
        x_start = max(0, ox - r)
        x_end = min(WIDTH - 1, ox + r)
        span_width = x_end - x_start + 1

        if span_width > 0:
            for row in range(y_start, y_end + 1):
                display.set_pen(sky_pens[row])
                display.pixel_span(x_start, row, span_width)

        self.drawn[buf] = None

    def draw(self, buf):
        cx = int(self.x)
        cy = int(self.y)
        r = self.radius

        if r <= 2:
            display.set_pen(snow_pens[3])
            display.circle(cx, cy, r)
            display.set_pen(snow_pens[-1])
            display.pixel(cx, cy)
        else:
            for step in range(r, 0, -1):
                ratio = 1.0 - ((step - 1) / (r - 1))
                pen_idx = int(ratio * (SNOW_LEVELS - 1))
                display.set_pen(snow_pens[pen_idx])
                display.circle(cx, cy, step)

        self.drawn[buf] = (cx, cy, r)


flakes = [Snowflake(start_random_y=True) for _ in range(100)]

buf = 0
while True:
    # 1. Erase all old flake bounding boxes on the current back buffer first
    for flake in flakes:
        flake.erase_old(buf)

    # 2. Update positions and draw all new flakes onto the current back buffer
    for flake in flakes:
        flake.update()
        flake.draw(buf)

    display.update()
    buf ^= 1