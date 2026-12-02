"""Uploaded BattleMaps application emoji IDs and formatting helpers."""

from __future__ import annotations

import re

from src.core.aw2_data import COUNTRY_ID_TO_PREFIX, UNIT_ID_TO_SPRITE_NAME


APP_EMOJI_IDS = {
    "aw_aa": 1577725866035781752,
    "aw_ab": 1577725868158226513,
    "aw_ar": 1577725870984921239,
    "aw_bd": 1577725873384202412,
    "aw_bh": 1577725875615699044,
    "aw_bm": 1577725877951791105,
    "aw_ci": 1577725880254595112,
    "aw_coin": 1577725882460668055,
    "aw_ge": 1577725885119856731,
    "aw_gs": 1577725887816933538,
    "aw_js": 1577725890098634974,
    "aw_league": 1577725892703031346,
    "aw_ne": 1577725895114887348,
    "aw_neutral": 1577725897929138248,
    "aw_os": 1577725900538126579,
    "aw_pc": 1577725903130075387,
    "aw_pl": 1577725905277550778,
    "aw_rf": 1577725907404329030,
    "aw_sc": 1577725909522317362,
    "aw_tg": 1577725911434797128,
    "aw_uw": 1577725913607438488,
    "aw_wn": 1577725915704598619,
    "aw_yc": 1577725918045012158,
    "co_adder": 1577725920188563527,
    "co_andy": 1577725922742632509,
    "co_cloneandy": 1577725925053694155,
    "co_colin": 1577725927213895721,
    "co_drake": 1577725929201995807,
    "co_eagle": 1577725931630366900,
    "co_flak": 1577725933765533917,
    "co_grimm": 1577730454826524854,
    "co_grit": 1577725935854161991,
    "co_hachi": 1577725938156830861,
    "co_hawke": 1577725940086341794,
    "co_jake": 1577730461365440573,
    "co_javier": 1577730463542411295,
    "co_jess": 1577725942695202976,
    "co_jugger": 1577730467195523314,
    "co_kanbei": 1577725944834166935,
    "co_kindle": 1577730470924525699,
    "co_koal": 1577730473638236300,
    "co_lash": 1577725947963117658,
    "co_max": 1577725950806859816,
    "co_nell": 1577725953243881492,
    "co_olaf": 1577725955571454064,
    "co_sami": 1577725957836374222,
    "co_sensei": 1577725960105758720,
    "co_sasha": 1577730485323305041,
    "co_sonja": 1577725962441982003,
    "co_sturm": 1577725964543201332,
    "co_thebeast": 1577725966661193828,
    "co_rachel": 1577730481775181958,
    "co_vonbolt": 1577730493544276212,
    "action_create_game": 1577730398098559187,
    "action_favorites": 1577730400464150578,
    "action_map_analysis": 1577730403131727943,
    "action_view_games": 1577730405719875817,
    "prop_airport": 1577725968783507586,
    "prop_base": 1577725971019071548,
    "prop_city": 1577725973183471698,
    "prop_comtower": 1577725975586676756,
    "prop_hq": 1577725977927090277,
    "prop_lab": 1577725980120973412,
    "prop_port": 1577725982553538671,
    "unit_antiair": 1577725985980162048,
    "unit_apc": 1577725988425564342,
    "unit_artillery": 1577725990736629810,
    "unit_battleship": 1577725993001418833,
    "unit_bcopter": 1577725995576983552,
    "unit_blackboat": 1577725998621790238,
    "unit_blackbomb": 1577726001041899541,
    "unit_bomber": 1577726003705290833,
    "unit_carrier": 1577726005852774592,
    "unit_cruiser": 1577726008055042169,
    "unit_fighter": 1577726010458251405,
    "unit_infantry": 1577726012769177660,
    "unit_lander": 1577726015030173859,
    "unit_mdtank": 1577726017508876298,
    "unit_mech": 1577726019560022107,
    "unit_megatank": 1577726021837398107,
    "unit_missile": 1577726024383463545,
    "unit_neotank": 1577726027604566276,
    "unit_piperunner": 1577726030423261184,
    "unit_recon": 1577726032553971912,
    "unit_rocket": 1577726034575491273,
    "unit_stealth": 1577726036827971774,
    "unit_sub": 1577726039000617060,
    "unit_tank": 1577726041290576023,
    "unit_tcopter": 1577726043488391278,
}

COUNTRY_CODE_ALIASES = {"jc": "js", "ww": "wn"}


def app_emoji(name: str | None) -> str:
    """Return an application emoji mention, or an empty string if unmapped."""
    if not name:
        return ""
    emoji_id = APP_EMOJI_IDS.get(name)
    if not emoji_id:
        return ""
    return f"<:{name}:{emoji_id}>"


def country_emoji(country: str | int | None) -> str:
    """Resolve an AWBW country code or renderer country ID to its logo emoji."""
    if country is None:
        return ""
    if isinstance(country, int):
        prefix = "neutral" if country == 0 else COUNTRY_ID_TO_PREFIX.get(country, "")
    else:
        prefix = country.strip().lower()
        prefix = COUNTRY_CODE_ALIASES.get(prefix, prefix)
    return app_emoji(f"aw_{prefix}") if prefix else ""


def co_emoji(name: str | None) -> str:
    """Resolve a CO name to its uploaded portrait emoji when available."""
    if not name:
        return ""
    slug = re.sub(r"[^a-z0-9]", "", name.lower())
    return app_emoji(f"co_{slug}")


def unit_emoji(unit_id: int) -> str:
    """Resolve an AWBW unit ID to its uploaded OS sprite emoji."""
    sprite_name = UNIT_ID_TO_SPRITE_NAME.get(unit_id)
    if not sprite_name:
        return ""
    slug = re.sub(r"[^a-z0-9]", "", sprite_name)
    return app_emoji(f"unit_{slug}")


def unit_name_emoji(name: str | None) -> str:
    """Resolve a league unit name such as ``Black Bomb`` to its sprite emoji."""
    if not name:
        return ""
    slug = re.sub(r"[^a-z0-9]", "", name.lower())
    return app_emoji(f"unit_{slug}")


PROPERTY_EMOJIS = {
    101: "prop_hq",
    102: "prop_city",
    103: "prop_base",
    104: "prop_airport",
    105: "prop_port",
    106: "prop_comtower",
    107: "prop_lab",
}
