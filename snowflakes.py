from picographics import PicoGraphics, PEN_RGB555
import random

# Constants to play with
NUMBER_OF_SNOWFLAKES = 200

# Set up our display
graphics = PicoGraphics(pen_type=PEN_RGB555, width=640, height=480)

WIDTH, HEIGHT = graphics.get_bounds()

BLACK = graphics.create_pen(0, 0, 0)
WHITE = graphics.create_pen(255, 255, 255)

snowflakes = []


def new_snowflake():
    # Create a new SNOWFLAKE, with initial x, y, and size
    snowflake = [
        # x
        random.randint(0, WIDTH),
        # y
        random.randint(0, HEIGHT),
        # radius
        random.randint(1, 5),
        # speed
        random.randint(10, 20) / 5,
    ]
    return snowflake


for i in range(0, NUMBER_OF_SNOWFLAKES):
    snowflakes.append(new_snowflake())

while True:
    graphics.set_pen(BLACK)
    graphics.clear()
    graphics.set_pen(WHITE)
    for i in range(0, NUMBER_OF_SNOWFLAKES):
        # Load a SNOWFLAKE from the SNOWFLAKEs list
        s = snowflakes[i]

        # Update x
        # s[0] = s[0] * s[2]

        # Update y
        # s[1] = s[1] * s[3]
        s[1] = s[1] + s[3]

        if s[1] > HEIGHT:
            # This SNOWFLAKE has fallen off the screen
            # Replace it with a new one
            s = new_snowflake()

        # Save the updated SNOWFLAKE to the list
        snowflakes[i] = s

        graphics.circle(int(s[0]), int(s[1]), int(s[2]))
    graphics.update()
