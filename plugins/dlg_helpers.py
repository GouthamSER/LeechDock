"""Small helpers that direct_link_generator.py expects (originally from mirror-leech-telegram-bot).

direct_link_generator.py itself is untouched except for its import block, which now points here.
"""
from re import match

import config


class DirectDownloadLinkException(Exception):
    pass


PASSWORD_ERROR_MESSAGE = """
<b>This link requires a password!</b>
- Insert sign <b>::</b> after the link and write the password after the sign.
<b>Example:</b> {}::love you
<i>Note: No spaces between the signs <b>::</b>
For the password, you can use a space!</i>
"""


class _Config:
    """Reads the optional keys from config.py / env (empty when unset)."""

    def __getattr__(self, name):
        return getattr(config, name, "") or ""


Config = _Config()


def is_share_link(url):
    return bool(
        match(
            r"https?:\/\/.+\.gdtot\.\S+|https?:\/\/(filepress|filebee|appdrive|gdflix|www.jiodrive)\.\S+",
            url,
        )
    )


def speed_string_to_bytes(size_text: str):
    size = 0
    size_text = size_text.lower()
    if "k" in size_text:
        size += float(size_text.split("k")[0]) * 1024
    elif "m" in size_text:
        size += float(size_text.split("m")[0]) * 1048576
    elif "g" in size_text:
        size += float(size_text.split("g")[0]) * 1073741824
    elif "t" in size_text:
        size += float(size_text.split("t")[0]) * 1099511627776
    elif "b" in size_text:
        size += float(size_text.split("b")[0])
    return size


# url_shortener_bypass.py was not provided: shortener bypass is OFF (links go to the site matchers as-is).
def is_url_shortener(domain):
    return False


def bypass_shortener(link):
    return link
