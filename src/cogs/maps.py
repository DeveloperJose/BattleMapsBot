import discord
import aiohttp
from discord import app_commands, ui
from discord.ext import commands, tasks
import re
import traceback
import logging
import time
import asyncio
import math
from collections import deque
from contextlib import suppress
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlparse

from src.core.repository import MapRepository
from src.core.league import LeagueRepository
from src.core.aw2_renderer import AW2Renderer
from src.core.sprite_renderer import DotSpriteRenderer
from src.core.stats import BotStats
from src.utils.awbw_data import CTRY_NAMES, UNIT_NAMES
from src.utils.app_emojis import (
    PROPERTY_EMOJIS,
    app_emoji,
    co_emoji,
    country_emoji,
    unit_emoji,
    unit_name_emoji,
)
from src.utils.map_helpers import format_k, count_properties, count_units

logger = logging.getLogger(__name__)
MAX_MAP_TILES = 80 * 80
MAX_MAP_LINK_BATCH_SIZE = 5
MAP_LINK_DEBOUNCE_SECONDS = 2
MAP_CHANNEL_LIMIT = 10
MAP_CHANNEL_WINDOW_SECONDS = 60

RE_AWL = re.compile(
    r"(?i)https?://(?:www\.)?awbw\.amarriner\.com/prevmaps\.php\?(?:[^\s#]*?&)?maps_id=(?P<id>[0-9]+)"
)
RE_GAME = re.compile(
    r"(?i)https?://(?:www\.)?awbw\.amarriner\.com/game\.php\?games_id=(?P<id>[0-9]+)(?:&ndx=(?P<ndx>[0-9]+))?"
)


def _format_date(value: object) -> str:
    """Format AWBW's date-only values without inventing a timezone."""
    text = str(value).strip()
    for date_format in ("%m/%d/%Y", "%Y-%m-%d"):
        try:
            parsed = datetime.strptime(text, date_format)
            return f"{parsed.day} {parsed:%b %Y}"
        except ValueError:
            continue
    return text


def _format_rating(value: object) -> str:
    """Use readable, consistent thousands separators for ratings."""
    try:
        rating = float(str(value).replace(",", ""))
    except TypeError, ValueError:
        return str(value)
    return f"{int(rating):,}" if rating.is_integer() else f"{rating:,.2f}"


class TabbedMapView(ui.View):
    def __init__(self, awbw_id: int, embeds: dict):
        super().__init__(timeout=None)
        self.awbw_id = awbw_id
        self.embeds = embeds
        if "tiers" not in embeds:
            self.remove_item(self.tab_tiers)
        if "details" not in embeds:
            self.remove_item(self.tab_details)

    @ui.button(
        label="Preview",
        emoji="🗺️",
        style=discord.ButtonStyle.primary,
        custom_id="map_tab_preview",
        disabled=True,
    )
    async def tab_preview(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.defer()

    @ui.button(
        label="League Info",
        emoji="<:aw_league:1577725892703031346>",
        style=discord.ButtonStyle.secondary,
        custom_id="map_tab_tiers",
    )
    async def tab_tiers(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_message(
            embed=self.embeds["tiers"], ephemeral=True
        )

    @ui.button(
        label="Map Details",
        emoji="ℹ️",
        style=discord.ButtonStyle.secondary,
        custom_id="map_tab_details",
    )
    async def tab_details(self, interaction: discord.Interaction, button: ui.Button):
        await interaction.response.send_message(
            embed=self.embeds["details"], ephemeral=True
        )


class PersistentMapView(ui.View):
    """Restore Map Details and League Info buttons after a bot restart."""

    def __init__(self, cog: "Maps"):
        super().__init__(timeout=None)
        self.cog = cog

    @ui.button(
        label="League Info",
        emoji="<:aw_league:1577725892703031346>",
        style=discord.ButtonStyle.secondary,
        custom_id="map_tab_tiers",
    )
    async def tab_tiers(self, interaction: discord.Interaction, button: ui.Button):
        await self._send_embed(interaction, "tiers")

    @ui.button(
        label="Map Details",
        emoji="ℹ️",
        style=discord.ButtonStyle.secondary,
        custom_id="map_tab_details",
    )
    async def tab_details(self, interaction: discord.Interaction, button: ui.Button):
        await self._send_embed(interaction, "details")

    async def _send_embed(self, interaction: discord.Interaction, embed_name: str):
        map_id = self.cog.get_map_id_from_message(interaction.message)
        if map_id is None:
            await interaction.response.send_message(
                "I could not identify the map for this preview.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        embed = await self.cog.get_map_detail_embed(map_id, embed_name)
        if embed is None:
            await interaction.followup.send(
                "I could not reload this map's details.", ephemeral=True
            )
            return
        await interaction.followup.send(embed=embed, ephemeral=True)


class MapLinkBatchView(ui.View):
    """Select an additional map preview without changing the shared message."""

    def __init__(self, cog: "Maps", map_options: list[tuple[int, str]]):
        super().__init__(timeout=15 * 60)
        self.cog = cog
        self.current_map_id = map_options[0][0]
        self.selector = ui.Select(
            placeholder="Open another map preview",
            custom_id="map_batch_select_v1",
            options=[
                discord.SelectOption(
                    label=name[:100],
                    value=str(map_id),
                    description=f"Map ID: {map_id}",
                    default=index == 0,
                )
                for index, (map_id, name) in enumerate(map_options)
            ],
        )
        self.selector.callback = self.select_map
        self.add_item(self.selector)

    async def select_map(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_map_batch_selection(
            interaction, self.selector.values
        )


    async def _send_details(
        self, interaction: discord.Interaction, embed_name: str
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        embed = await self.cog.get_map_detail_embed(self.current_map_id, embed_name)
        if embed is None:
            await interaction.followup.send(
                "I could not load this map's details.", ephemeral=True
            )
            return
        await interaction.followup.send(embed=embed, ephemeral=True)

    @ui.button(
        label="League Info",
        emoji="<:aw_league:1577725892703031346>",
        style=discord.ButtonStyle.secondary,
    )
    async def league_info(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        await self._send_details(interaction, "tiers")

    @ui.button(label="Map Details", emoji="ℹ️", style=discord.ButtonStyle.secondary)
    async def map_details(
        self, interaction: discord.Interaction, button: ui.Button
    ) -> None:
        await self._send_details(interaction, "details")


class PersistentMapLinkBatchView(ui.View):
    """Fallback handler for batch selectors after the bot restarts."""

    def __init__(self, cog: "Maps"):
        super().__init__(timeout=None)
        self.cog = cog
        self.selector = ui.Select(
            placeholder="Open another map preview",
            custom_id="map_batch_select_v1",
            options=[discord.SelectOption(label="Map", value="0")],
        )
        self.selector.callback = self.select_map
        self.add_item(self.selector)

    async def select_map(self, interaction: discord.Interaction) -> None:
        selected_values = interaction.data.get("values", []) if interaction.data else []
        await self.cog.handle_map_batch_selection(interaction, selected_values)


class LegacyMapBatchSelect(ui.DynamicItem[ui.Select], template=r"^[0-9a-f]{32}$"):
    """Handle batch selectors created before they had a stable custom ID."""

    def __init__(self, cog: "Maps", item: ui.Select):
        super().__init__(item)
        self.cog = cog

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Item,
        match: re.Match[str],
    ) -> "LegacyMapBatchSelect":
        cog = interaction.client.get_cog("Maps")
        if cog is None or not isinstance(item, ui.Select):
            raise ValueError("Map batch selector handler is unavailable")
        return cls(cog, item)

    async def callback(self, interaction: discord.Interaction) -> None:
        await self.cog.handle_map_batch_selection(
            interaction, self.item.values
        )


class Maps(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.repo = MapRepository()
        self.league = LeagueRepository(self.repo.client)
        self.renderer = AW2Renderer()
        self.sprite_renderer = DotSpriteRenderer()
        self._map_channel_events: dict[int, deque[float]] = {}
        self._auto_map_limit_notices: dict[int, float] = {}
        self._pending_map_link_batches: dict[tuple[int, int], dict] = {}
        self._pending_map_link_tasks: dict[tuple[int, int], asyncio.Task] = {}
        self._persistent_view = PersistentMapView(self)
        self._persistent_batch_view = PersistentMapLinkBatchView(self)

    async def cog_load(self):
        self.bot.add_view(self._persistent_view)
        self.bot.add_view(self._persistent_batch_view)
        self.bot.add_dynamic_items(LegacyMapBatchSelect)
        self.refresh_league.start()
        self.refresh_standings.start()

    @tasks.loop(minutes=5)
    async def refresh_league(self):
        # Check periodically; the shared cache only fetches once every six hours.
        await self.league.refresh()

    @tasks.loop(hours=1)
    async def refresh_standings(self):
        """Refresh public ladder snapshots at most once per 24 hours."""
        try:
            await self.repo.get_league_rankings()
        except Exception:
            logger.exception("Could not refresh daily AWBW ladder snapshots")

    async def cog_unload(self):
        self.bot.remove_view(self._persistent_view)
        task = self.refresh_league.get_task()
        self.refresh_league.cancel()
        self.refresh_standings.cancel()
        if task is not None:
            with suppress(asyncio.CancelledError):
                await task
        for batch_task in self._pending_map_link_tasks.values():
            batch_task.cancel()
        self._pending_map_link_tasks.clear()
        self._pending_map_link_batches.clear()
        await self.repo.close()

    @staticmethod
    def _window_remaining(
        events: deque[float], limit: int, window_seconds: int, amount: int, now: float
    ) -> int:
        while events and now - events[0] >= window_seconds:
            events.popleft()
        if len(events) + amount <= limit:
            return 0
        return max(1, math.ceil(window_seconds - (now - events[0])))

    @staticmethod
    def _record_events(events: deque[float], amount: int, now: float) -> None:
        events.extend([now] * amount)

    def _take_channel_map_slot(self, channel_id: int) -> int:
        now = time.monotonic()
        events = self._map_channel_events.setdefault(channel_id, deque())
        remaining = self._window_remaining(
            events, MAP_CHANNEL_LIMIT, MAP_CHANNEL_WINDOW_SECONDS, 1, now
        )
        if remaining == 0:
            self._record_events(events, 1, now)
        return remaining

    def build_embeds(
        self,
        awbw_id: int,
        map_data: dict,
        preview_filename: str,
        league_data: dict | None = None,
    ) -> dict:
        author = map_data.get("author", "Unknown")
        author_url = f"https://awbw.amarriner.com/profile.php?username={quote(author)}"
        is_game = map_data.get("source") == "game"
        game_id = map_data.get("game_id")
        map_id = map_data.get("id", awbw_id)
        game_ndx = map_data.get("game_ndx")
        source_url = (
            f"https://awbw.amarriner.com/game.php?games_id={game_id}"
            + (f"&ndx={game_ndx}" if game_ndx is not None else "")
            if is_game
            else f"https://awbw.amarriner.com/prevmaps.php?maps_id={awbw_id}"
        )

        if is_game:
            map_line = f"**Map:** [{map_data.get('map_name', 'Unknown')}](https://awbw.amarriner.com/prevmaps.php?maps_id={map_id})"
        else:
            if author == "[Unknown]":
                author_line = "**Author:** [Unknown]"
            else:
                author_line = f"**Author:** [{author}]({author_url})"

        if is_game:
            preview_links = f"[Game]({source_url}) ・ [Move Planner](https://awbw.amarriner.com/moveplanner.php?games_id={game_id})"
        else:
            preview_links = (
                f"{app_emoji('action_view_games')} "
                f"[Games](https://awbw.amarriner.com/gamescurrent.php?maps_id={awbw_id}) ・ "
                f"{app_emoji('action_create_game')} "
                f"[New Game](https://awbw.amarriner.com/create.php?maps_id={awbw_id}) ・ "
                f"[Planner](https://awbw.amarriner.com/moveplanner.php?maps_id={awbw_id}) ・ "
                f"{app_emoji('action_map_analysis')} "
                f"[Map Analysis](https://awbw.amarriner.com/analysis.php?maps_id={awbw_id})"
            )

        prop_counts, income = count_properties(map_data.get("terr", []))
        unit_counts = count_units(map_data.get("unit", []))

        active_ctries = [
            i for i in range(21) if prop_counts.get(i) or unit_counts.get(i)
        ]
        active_ctries.sort(key=lambda i: (0 if prop_counts.get(i) else 1, i))

        size_w = map_data.get("size_w", 0)
        size_h = map_data.get("size_h", 0)
        analysis = map_data.get("analysis", {})
        first_published = analysis.get("first_published")
        last_modified = analysis.get(
            "last_published", map_data.get("published", "Unknown")[:10]
        )
        if first_published:
            first_published = _format_date(first_published)
        last_modified = _format_date(last_modified)
        active_players = len([i for i in active_ctries if i != 0])
        if is_game:
            game_lines = [map_line]
            if map_data.get("game_players"):
                player_rows = []
                for player in map_data["game_players"]:
                    if isinstance(player, dict):
                        username = str(player.get("username", ""))
                        icons = [
                            country_emoji(player.get("country_code")),
                            co_emoji(player.get("co_name")),
                        ]
                    else:
                        username = str(player)
                        icons = []
                    player_label = discord.utils.escape_markdown(username)
                    player_rows.append(
                        " ".join(icon for icon in (*icons, player_label) if icon)
                    )
                game_lines.append("**Players:** " + " ・ ".join(player_rows))
            turn_country = country_emoji(map_data.get("current_turn_country"))
            day_prefix = f"{turn_country} " if turn_country else ""
            if game_ndx is not None and isinstance(game_ndx, int):
                turn = ((game_ndx) // active_players) + 1
                turn_decimal = (game_ndx) % active_players
                game_lines.append(
                    f"{day_prefix}**Day:** {turn}.{turn_decimal} / {map_data.get('current_game_day', '?')}"
                )
            else:
                game_lines.append(
                    f"{day_prefix}**Day:** {map_data.get('game_day', '?')}"
                )
            header_desc = "\n".join(game_lines) + "\n"
        else:
            timing = (
                f"**Published:** {first_published} ・ "
                f"**Last Modified:** {last_modified}"
                if first_published
                else f"**Last Modified:** {last_modified}"
            )
            army_icons = "".join(
                country_emoji(ctry_id) for ctry_id in active_ctries if ctry_id != 0
            )
            army_suffix = f" {army_icons}" if army_icons else ""
            header_desc = f"{author_line} ・ **Players:** {active_players}{army_suffix} ・ **Size:** {size_w}x{size_h} ・ {timing}\n"
        if is_game:
            header_desc += preview_links
        else:
            categories = map_data.get("categories")
            if categories is not None:
                category_text = (
                    ", ".join(
                        discord.utils.escape_markdown(category)
                        for category in categories
                    )
                    if categories
                    else "None"
                )
                header_desc += f"**Categories:** {category_text}\n"
            header_desc += preview_links
        title = map_data.get("name", f"Game {game_id}" if is_game else f"Map {awbw_id}")

        # Preview embed (AW2 sprites) - primary tab with embedded image
        preview_embed = discord.Embed(
            title=title,
            url=source_url,
            description=header_desc,
        )
        preview_embed.set_image(url=f"attachment://{preview_filename}")

        if not active_ctries:
            prop_embed = discord.Embed(
                title=title,
                url=source_url,
                description=f"{header_desc}\n\nNo properties found on this map.",
            )
        else:
            total_props_all = sum(sum(c.values()) for c in prop_counts.values())

            hq_count = sum(p.get(101, 0) for p in prop_counts.values())
            city_count = sum(p.get(102, 0) for p in prop_counts.values())
            base_count = sum(p.get(103, 0) for p in prop_counts.values())
            air_count = sum(p.get(104, 0) for p in prop_counts.values())
            port_count = sum(p.get(105, 0) for p in prop_counts.values())

            income_props = hq_count + city_count + base_count + air_count + port_count

            base_income_k = 2 if map_data.get("is_hfog", False) else 1
            total_income_all = income_props * base_income_k

            players = map_data.get("player_count", active_players)
            funds_per_player = (
                round(total_income_all / players, 1) if players > 0 else 0
            )
            funds_per_base = (
                round(total_income_all / base_count, 1) if base_count > 0 else 0
            )
            coin_icon = app_emoji("aw_coin")
            player_income_icons = coin_icon + app_emoji("unit_infantry")
            base_income_icons = coin_icon + app_emoji("prop_base")

            stats_desc = (
                f"{header_desc}\n\n━━━ {app_emoji('aw_coin')} **Income** ━━━\n"
                f"**Total properties:** {total_props_all}\n"
                f"**Total income:** {coin_icon} {format_k(total_income_all * 1000)}/day\n"
                f"**Income per player:** {player_income_icons} {format_k(funds_per_player * 1000)}/day\n"
                f"**Income per base:** {base_income_icons} {format_k(funds_per_base * 1000)}/day"
            )

            prop_embed = discord.Embed(
                title=title,
                url=source_url,
                description=stats_desc,
            )

            for ctry_id in active_ctries:
                name = CTRY_NAMES.get(ctry_id, f"Country {ctry_id}")
                props = prop_counts.get(ctry_id, {})
                hq = props.get(101, 0)
                city = props.get(102, 0)
                base = props.get(103, 0)
                air = props.get(104, 0)
                port = props.get(105, 0)
                tower = props.get(106, 0)
                lab = props.get(107, 0)
                inc = format_k(income.get(ctry_id, 0))

                prop_parts = []
                for terrain_id, label, count in (
                    (101, "HQ", hq),
                    (107, "Lab", lab),
                    (106, "Tower", tower),
                    (102, "City", city),
                    (103, "Base", base),
                    (104, "Airport", air),
                    (105, "Port", port),
                ):
                    if count > 0:
                        icon = app_emoji(PROPERTY_EMOJIS[terrain_id])
                        prop_parts.append(f"{icon} **{label}:** {count}")

                unit_parts = []
                for unit_id, count in sorted(unit_counts.get(ctry_id, {}).items()):
                    icon = unit_emoji(unit_id)
                    unit_name = UNIT_NAMES.get(unit_id, f"Unit {unit_id}")
                    unit_parts.append(
                        f"{icon + ' ' if icon else ''}**{unit_name}:** {count}"
                    )

                prop_text = " ・ ".join(prop_parts) if prop_parts else "No properties"
                if unit_parts:
                    prop_text += "\n**Predeployed units:** " + " ・ ".join(unit_parts)

                prop_embed.add_field(
                    name=f"{country_emoji(ctry_id)} {name} — {inc}/day",
                    value=prop_text,
                    inline=False,
                )

        fetched_at = map_data.get("fetched_at")
        if fetched_at is not None:
            for embed in (preview_embed, prop_embed):
                embed.set_footer(text="Map data last fetched")
                embed.timestamp = datetime.fromtimestamp(fetched_at, timezone.utc)

        embeds = {"preview": preview_embed}
        if league_data:
            modes = {"std": "Standard", "fog": "Fog", "hf": "High Funds"}
            sections = []
            for setup in league_data["setups"]:
                lines = [f"**{modes[setup['mode']]} GL**"]
                for tier in setup["tiers"]:
                    tier_name = discord.utils.escape_markdown(tier["name"])
                    names = (
                        ", ".join(
                            " ".join(
                                part
                                for part in (
                                    co_emoji(name),
                                    discord.utils.escape_markdown(name),
                                )
                                if part
                            )
                            for name in tier["cos"]
                        )
                        or "None"
                    )
                    lines.append(f"**{tier_name}:** {names}")
                if not setup["tiers"]:
                    lines.append("No enabled tiers.")
                bans = (
                    ", ".join(
                        " ".join(
                            part
                            for part in (
                                unit_name_emoji(ban),
                                discord.utils.escape_markdown(ban),
                            )
                            if part
                        )
                        for ban in setup["unit_bans"]
                    )
                    or "None"
                )
                lines.extend(
                    [
                        "",
                        f"**Unit bans:** {bans}",
                        f"**Unit limit:** {setup['unit_limit']}",
                        f"**Capture limit:** {setup['cap_limit']}",
                    ]
                )
                sections.append("\n".join(lines))
            sections.append(
                f"[View Global League Settings](https://awbw.amarriner.com/newleaguesetups.php)\n"
                f"*League settings last fetched <t:{int(league_data['fetched_at'])}:f> "
                f"(<t:{int(league_data['fetched_at'])}:R>)*"
            )
            embeds["tiers"] = discord.Embed(
                title=title,
                url=source_url,
                description="\n\n".join(sections),
            )
        embeds["details"] = prop_embed
        if analysis:
            analysis_url = f"https://awbw.amarriner.com/analysis.php?maps_id={map_id}"
            game_fields = (
                ("games", "Games"),
                ("game_days", "Game days"),
                ("avg_game_days", "Average game days"),
                ("real_time_days", "Real-time days"),
                ("avg_rt_days", "Average real-time days"),
                ("official_games", "Official games"),
                ("team_games", "Team games"),
                ("no_cop_games", "No COP games"),
            )
            game_lines = [
                f"**{label}:** {analysis[key]}"
                for key, label in game_fields
                if key in analysis
            ]
            prop_embed.add_field(
                name="━━━ 📊 Game Data ━━━",
                value="\n".join(game_lines),
                inline=False,
            )
            map_stat_lines = [
                f"**{label}:** {analysis[key]}"
                for key, label in (
                    ("rating", "Rating"),
                    ("comments", "Comments"),
                    ("favorites", "Favorites"),
                )
                if key in analysis
            ]
            if map_stat_lines:
                prop_embed.add_field(
                    name="━━━ 📌 Map Stats ━━━",
                    value="\n".join(map_stat_lines),
                    inline=False,
                )
            countries = analysis.get("countries", [])
            if countries:
                country_lines = [
                    f"{country_emoji(row.get('code'))} **{row['country']}:** {row['wins']} wins ({row['win_pct']})"
                    for row in countries
                ]
                prop_embed.add_field(
                    name="━━━ 🏳️ Country Data ━━━",
                    value="\n".join(country_lines),
                    inline=False,
                )
            cos = analysis.get("cos", [])
            if cos:
                co_lines = [
                    f"{co_emoji(row['name'])} **{row['name']}:** {row['chosen']} picks ({row['chosen_pct']}) ・ {row['record']} ・ {row['win_pct']} win"
                    for row in cos[:8]
                ]
                prop_embed.add_field(
                    name="━━━ ⭐ Most-Picked COs ━━━",
                    value="\n".join(co_lines),
                    inline=False,
                )
            prop_embed.add_field(
                name="\u200b",
                value=f"[View Full AWBW Analysis]({analysis_url})",
                inline=False,
            )
        return embeds

    def get_map_id_from_message(self, message: discord.Message | None) -> int | None:
        if message is None:
            return None
        for embed in message.embeds:
            match = re.search(r"[?&]maps_id=(\d+)", embed.url or "")
            if match:
                return int(match.group(1))
        return None

    async def handle_map_batch_selection(
        self, interaction: discord.Interaction, selected_values: list[str]
    ) -> None:
        # Acknowledge before inspecting state or doing any work, since Discord
        # expires unacknowledged component interactions after a few seconds.
        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            if not selected_values:
                raise ValueError("Map selector interaction did not include a value")
            map_id = int(selected_values[0])
            message = interaction.message
            current_map_id = self.get_map_id_from_message(message)
            available_map_ids = {
                int(option.value)
                for row in (message.components if message else [])
                for component in row.children
                if isinstance(component, discord.SelectMenu)
                for option in component.options
            }
            if map_id not in available_map_ids:
                raise ValueError(f"Map {map_id} was not in the batch selector")
            if map_id == current_map_id:
                await interaction.followup.send(
                    "That map is already shown above.", ephemeral=True
                )
                return

            result = await self.generate_map_response(
                map_id, include_optional_data=False
            )
            if result is None:
                await interaction.followup.send(
                    f"I could not load map {map_id}.", ephemeral=True
                )
                return

            embed, files, view = result
            await interaction.followup.send(
                embed=embed, files=files, view=view, ephemeral=True
            )
        except Exception:
            logger.exception("Could not load selected map preview")
            await interaction.followup.send(
                "I could not load that map preview. Please try again.",
                ephemeral=True,
            )

    async def get_map_detail_embed(
        self, map_id: int, embed_name: str
    ) -> discord.Embed | None:
        try:
            map_data = await self.repo.get_map_data(map_id)
            league_data = (
                await self.league.get_map_setups(map_id)
                if embed_name == "tiers"
                else None
            )
            if embed_name == "details":
                try:
                    map_data["analysis"] = await self.repo.get_map_analysis(map_id)
                except aiohttp.ClientError, asyncio.TimeoutError, ConnectionError:
                    logger.warning("Could not fetch analysis for map %s", map_id)
            embeds = self.build_embeds(
                map_id, map_data, f"awbw_{map_id}.webp", league_data
            )
            return embeds.get(embed_name)
        except Exception:
            logger.exception("Could not rebuild %s for map %s", embed_name, map_id)
            return None

    async def generate_map_response(
        self, awbw_id: int, include_optional_data: bool = True
    ) -> tuple[discord.Embed, list[discord.File], ui.View] | None:
        try:
            map_data = await self.repo.get_map_data(
                awbw_id, include_categories=include_optional_data
            )
            width = int(map_data.get("size_w", 0))
            height = int(map_data.get("size_h", 0))
            if width <= 0 or height <= 0:
                raise ValueError(f"Invalid map size {width}x{height}")
            if width * height > MAX_MAP_TILES:
                raise ValueError(f"Map {awbw_id} too large to render: {width}x{height}")

            # Generate AW2 preview image
            _, preview_bytes = self.renderer.render_map(map_data)

            # Create filename
            preview_filename = f"awbw_{awbw_id}.webp"

            # Create file object
            preview_file = discord.File(preview_bytes, filename=preview_filename)

            files = [preview_file]

            league_data = (
                await self.league.get_map_setups(awbw_id)
                if include_optional_data
                else None
            )
            if include_optional_data:
                try:
                    map_data["analysis"] = await self.repo.get_map_analysis(awbw_id)
                except aiohttp.ClientError, asyncio.TimeoutError, ConnectionError:
                    logger.warning("Could not fetch analysis for map %s", awbw_id)
            embeds = self.build_embeds(awbw_id, map_data, preview_filename, league_data)
            view = TabbedMapView(awbw_id, embeds)

            return embeds["preview"], files, view

        except Exception as e:
            logger.error(f"Error generating map {awbw_id}: {e}")
            traceback.print_exc()
            return None

    async def generate_game_response(
        self, game_id: int, ndx: int | None = None
    ) -> tuple[discord.Embed, list[discord.File], ui.View] | None:
        start_time = time.time()
        try:
            map_data = await self.repo.get_game_data(game_id, ndx)
            width = int(map_data.get("size_w", 0))
            height = int(map_data.get("size_h", 0))
            if width <= 0 or height <= 0:
                raise ValueError(f"Invalid game map size {width}x{height}")
            if width * height > MAX_MAP_TILES:
                raise ValueError(
                    f"Game {game_id} too large to render: {width}x{height}"
                )

            _, preview_bytes = self.renderer.render_map(map_data)
            preview_filename = f"awbw_game_{game_id}.webp"
            preview_file = discord.File(preview_bytes, filename=preview_filename)

            embeds = self.build_embeds(game_id, map_data, preview_filename)
            embeds.pop("tiers", None)
            embeds.pop("details", None)
            view = TabbedMapView(game_id, embeds)

            return embeds["preview"], [preview_file], view

        except Exception as e:
            logger.error(f"Error generating game {game_id}: {e}")
            traceback.print_exc()
            return None
        finally:
            BotStats().record_game_generation(time.time() - start_time, game_id)

    @staticmethod
    def parse_map_id(value: str) -> int | None:
        """Accept a map ID or an AWBW map-preview URL."""
        match = RE_AWL.search(value.strip("<>"))
        if match:
            return int(match.group("id"))
        value = value.strip()
        return int(value) if value.isdigit() else None

    async def generate_sprite_response(
        self, value: str
    ) -> tuple[discord.Embed, discord.File] | None:
        map_id = self.parse_map_id(value)
        if map_id is None:
            return None
        started = time.time()
        try:
            map_data = await self.repo.get_map_data(map_id, include_categories=False)
            width = int(map_data.get("size_w", 0))
            height = int(map_data.get("size_h", 0))
            if width <= 0 or height <= 0 or width * height > MAX_MAP_TILES:
                raise ValueError(f"Invalid map size {width}x{height}")
            animated, preview_bytes = self.sprite_renderer.render_map(map_data)
            preview_filename = f"awbw_sprite_{map_id}.{'gif' if animated else 'png'}"
            preview_file = discord.File(preview_bytes, filename=preview_filename)
            embed = self.build_embeds(map_id, map_data, preview_filename)["preview"]
            return embed, preview_file
        except Exception:
            logger.exception("Error generating dot-sprite preview for map %s", map_id)
            return None
        finally:
            BotStats().record_sprite_generation(time.time() - started, map_id)

    def parse_profile_username(self, value: str) -> str | None:
        value = value.strip("<>")
        if "profile.php" in value:
            username = parse_qs(urlparse(value).query).get("username", [""])[0]
        else:
            username = value
        username = username.strip()
        if not username or len(username) > 64 or "\n" in username or "\r" in username:
            return None
        return username

    async def generate_profile_response(self, value: str) -> discord.Embed | None:
        username = self.parse_profile_username(value)
        if username is None:
            return None
        started = time.time()
        try:
            profile = await self.repo.get_profile_data(username)
            ranks = await self.repo.get_profile_league_ranks(profile["username"])
            display_name = profile["username"]
            profile_url = (
                f"https://awbw.amarriner.com/profile.php?username={quote(display_name)}"
            )
            description_lines = []
            if profile.get("role"):
                description_lines.append(f"**Role:** {profile['role'].title()}")
            if profile.get("status"):
                description_lines.append(f"**Status:** {profile['status'].title()}")
            if profile.get("last_activity"):
                last_activity = profile.get("last_activity_timestamp")
                description_lines.append(
                    f"**Last Activity:** <t:{last_activity}:f> (<t:{last_activity}:R>)"
                    if last_activity
                    else f"**Last Activity:** {profile['last_activity']}"
                )
            embed = discord.Embed(
                title=display_name,
                url=profile_url,
                description="\n".join(description_lines) or None,
            )
            global_league = []
            if ranks.get("global_current"):
                global_league.append(
                    f"**Current Ladder Rank:** #{ranks['global_current']}"
                )
            if ranks.get("global_all_time"):
                global_league.append(
                    f"**All-Time Ladder Rank:** #{ranks['global_all_time']}"
                )
            if profile.get("official_rating"):
                global_league.append(
                    f"**Rating:** {_format_rating(profile['official_rating'])}"
                )
            mode_prefix = "" if ranks.get("global_std") is not None else "All-Time "
            mode_keys = (
                ("global_std", "Standard"),
                ("global_fog", "Fog"),
                ("global_hf", "High Funds"),
            )
            if mode_prefix:
                mode_keys = tuple(
                    (f"global_all_time_{key.removeprefix('global_')}", label)
                    for key, label in mode_keys
                )
            for key, label in mode_keys:
                if ranks.get(key) is not None:
                    global_league.append(
                        f"**{mode_prefix}{label}:** {_format_rating(ranks[key])}"
                    )
            if profile.get("global_record"):
                global_league.append(f"**W-L-D:** {profile['global_record']}")
            if global_league:
                embed.add_field(
                    name="Global League", value="\n".join(global_league), inline=True
                )
            live_league = profile.get("live_league")
            if live_league:
                live_lines = []
                if ranks.get("live"):
                    live_lines.append(f"**Unofficial Ladder Rank:** #{ranks['live']}")
                if ranks.get("live_elo"):
                    live_lines.append(
                        f"**Unofficial Overall Elo:** {_format_rating(ranks['live_elo'])}"
                    )
                for key, label in (
                    ("std_rating", "Standard"),
                    ("fog_rating", "Fog"),
                    ("hf_rating", "High Funds"),
                ):
                    if live_league.get(key):
                        live_lines.append(
                            f"**{label}:** {_format_rating(live_league[key])}"
                        )
                if live_league.get("record"):
                    live_lines.append(f"**W-L-D:** {live_league['record']}")
                if live_lines:
                    embed.add_field(
                        name="Live League", value="\n".join(live_lines), inline=True
                    )
            embed.add_field(
                name="Games",
                value=(
                    f"**Active:** {profile.get('current_games', 0)}\n"
                    f"**Their Turn:** {profile.get('games_to_move', 0)}"
                ),
                inline=True,
            )
            return embed
        except Exception:
            logger.exception("Error generating profile for %s", username)
            return None
        finally:
            BotStats().record_profile_generation(time.time() - started)

    @app_commands.command(name="map", description="Preview an AWBW map")
    @app_commands.describe(map="The AWBW map URL or ID")
    async def map_preview(self, interaction: discord.Interaction, map: str):
        map_id = self.parse_map_id(map)
        if map_id is None:
            await interaction.response.send_message(
                "Please provide an AWBW map URL or ID."
            )
            return
        remaining = self._take_channel_map_slot(interaction.channel_id or 0)
        if remaining:
            await interaction.response.send_message(
                f"Map previews in this channel are limited to {MAP_CHANNEL_LIMIT} per minute. "
                f"Please wait {remaining} seconds before trying again.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        result = await self.generate_map_response(map_id)
        if result:
            embed, files, view = result
            await interaction.followup.send(embed=embed, files=files, view=view)
        else:
            await interaction.followup.send(
                f"Error loading map ID {map_id}. Please check if the ID is valid."
            )

    @app_commands.command(name="game", description="Preview an AWBW game")
    @app_commands.describe(game="The AWBW game URL or ID")
    async def game_preview(self, interaction: discord.Interaction, game: str):
        game_reference = RE_GAME.search(game)
        if game_reference:
            game_id = int(game_reference.group("id"))
            ndx_text = game_reference.group("ndx")
            ndx = int(ndx_text) if ndx_text else None
        elif game.isdigit():
            game_id, ndx = int(game), None
        else:
            await interaction.response.send_message(
                "Please provide an AWBW game URL or ID."
            )
            return
        remaining = self._take_channel_map_slot(interaction.channel_id or 0)
        if remaining:
            await interaction.response.send_message(
                f"Preview posts in this channel are limited to {MAP_CHANNEL_LIMIT} per minute. "
                f"Please wait {remaining} seconds before trying again.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        result = await self.generate_game_response(game_id, ndx)
        if result:
            embed, files, view = result
            await interaction.followup.send(embed=embed, files=files, view=view)
        else:
            await interaction.followup.send(
                f"Error loading game ID {game_id}. Please check the ID and replay index."
            )

    @app_commands.command(name="profile", description="Preview an AWBW player profile")
    @app_commands.describe(player="An AWBW username or profile URL")
    async def profile_preview(self, interaction: discord.Interaction, player: str):
        if self.parse_profile_username(player) is None:
            await interaction.response.send_message(
                "Please provide a valid AWBW username or profile URL."
            )
            return
        remaining = self._take_channel_map_slot(interaction.channel_id or 0)
        if remaining:
            await interaction.response.send_message(
                f"Preview posts in this channel are limited to {MAP_CHANNEL_LIMIT} per minute. "
                f"Please wait {remaining} seconds before trying again.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        embed = await self.generate_profile_response(player)
        if embed:
            await interaction.followup.send(embed=embed)
        else:
            await interaction.followup.send(
                "Error loading that profile. Please provide a valid AWBW username or profile URL."
            )

    @app_commands.command(
        name="sprite", description="Create a dot-sprite AWBW map preview"
    )
    @app_commands.describe(map="The AWBW map URL or ID")
    async def sprite_preview(self, interaction: discord.Interaction, map: str):
        if self.parse_map_id(map) is None:
            await interaction.response.send_message(
                "Please provide an AWBW map URL or ID."
            )
            return
        remaining = self._take_channel_map_slot(interaction.channel_id or 0)
        if remaining:
            await interaction.response.send_message(
                f"Map previews in this channel are limited to {MAP_CHANNEL_LIMIT} per minute. "
                f"Please wait {remaining} seconds before trying again.",
                ephemeral=True,
            )
            return
        await interaction.response.defer()
        result = await self.generate_sprite_response(map)
        if result:
            embed, preview_file = result
            await interaction.followup.send(embed=embed, file=preview_file)
        else:
            await interaction.followup.send(
                "Error loading that map. Please provide an AWBW map URL or ID."
            )

    async def _send_map_link_preview(
        self, message: discord.Message, map_ids: list[int]
    ) -> None:
        unique_map_ids = list(dict.fromkeys(map_ids))
        selected_map_ids = unique_map_ids[:MAX_MAP_LINK_BATCH_SIZE]
        try:
            async with message.channel.typing():
                if len(selected_map_ids) == 1:
                    result = await self.generate_map_response(selected_map_ids[0])
                    map_options = []
                else:
                    map_data = await asyncio.gather(
                        *(
                            self.repo.get_map_data(map_id, include_categories=False)
                            for map_id in selected_map_ids
                        ),
                        return_exceptions=True,
                    )
                    map_options = [
                        (
                            map_id,
                            str(data.get("name") or f"Map {map_id}"),
                        )
                        if not isinstance(data, Exception)
                        else (map_id, f"Map {map_id}")
                        for map_id, data in zip(selected_map_ids, map_data)
                    ]
                    result = await self.generate_map_response(selected_map_ids[0])

            if result is None:
                return
            embed, files, view = result
            content = None
            if map_options:
                view = MapLinkBatchView(self, map_options)
                if len(unique_map_ids) > len(selected_map_ids):
                    content = (
                        f"Showing the first {len(selected_map_ids)} of "
                        f"{len(unique_map_ids)} map links."
                    )
            await message.reply(
                content=content,
                embed=embed,
                files=files,
                view=view,
                mention_author=False,
            )
        except Exception:
            logger.exception("Could not generate map link preview")

    async def _flush_map_link_batch(self, key: tuple[int, int]) -> None:
        try:
            await asyncio.sleep(MAP_LINK_DEBOUNCE_SECONDS)
        except asyncio.CancelledError:
            return

        batch = self._pending_map_link_batches.pop(key, None)
        self._pending_map_link_tasks.pop(key, None)
        if batch is None:
            return

        message: discord.Message = batch["message"]
        map_ids: list[int] = batch["map_ids"]
        channel_id = getattr(message.channel, "id", 0)
        remaining = self._take_channel_map_slot(channel_id)
        if remaining:
            now = time.monotonic()
            last_notice = self._auto_map_limit_notices.get(channel_id, 0)
            if now - last_notice >= MAP_CHANNEL_WINDOW_SECONDS:
                self._auto_map_limit_notices[channel_id] = now
                await message.reply(
                    "Automatic map previews in this channel are limited to "
                    f"{MAP_CHANNEL_LIMIT} per minute. "
                    f"Please wait {remaining} seconds.",
                    mention_author=False,
                )
            return

        await self._send_map_link_preview(message, map_ids)

    def _queue_map_link_preview(
        self, message: discord.Message, map_ids: list[int]
    ) -> None:
        channel_id = getattr(message.channel, "id", 0)
        key = (channel_id, message.author.id)
        batch = self._pending_map_link_batches.setdefault(
            key, {"message": message, "map_ids": []}
        )
        batch["message"] = message
        queued_ids: list[int] = batch["map_ids"]
        for map_id in map_ids:
            if map_id not in queued_ids:
                queued_ids.append(map_id)

        previous_task = self._pending_map_link_tasks.get(key)
        if previous_task is not None:
            previous_task.cancel()
        self._pending_map_link_tasks[key] = asyncio.create_task(
            self._flush_map_link_batch(key)
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot:
            return
        map_ids = [int(match.group("id")) for match in RE_AWL.finditer(message.content)]
        if map_ids:
            logger.info("Detected map link in message %s", message.id)
            self._queue_map_link_preview(message, map_ids)


async def setup(bot: commands.Bot):
    await bot.add_cog(Maps(bot))
