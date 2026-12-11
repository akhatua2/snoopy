"""Whether screenshots are muted in the panel.

Its own small module, so the panel can read and set it without loading the
screenshot collector (and the frameworks it needs) into the menu bar.
"""

import snoopy.config as config


def screen_on() -> bool:
    """Whether screenshots are on in the panel. On until someone mutes them."""
    return not config.SCREEN_OFF.exists()


def set_screen_on(on: bool) -> None:
    if on:
        config.SCREEN_OFF.unlink(missing_ok=True)
    else:
        config.SCREEN_OFF.parent.mkdir(parents=True, exist_ok=True)
        config.SCREEN_OFF.touch()
