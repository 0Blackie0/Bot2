import discord
import gspread
from oauth2client.service_account import ServiceAccountCredentials
import os
import asyncio
from datetime import datetime
import random
from discord import app_commands

# Load environment variables (from .env or system)
from dotenv import load_dotenv
load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
GOOGLE_JSON_PATH = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
GOOGLE_SHEET_KEY = os.getenv("GOOGLE_SHEET_KEY")
TARGET_ROLE_NAME = os.getenv("TARGET_ROLE_NAME", "Member")
SYNC_INTERVAL_SECONDS = int(os.getenv("SYNC_INTERVAL_SECONDS", "7200"))

# Check that the environment variables exist
if not DISCORD_TOKEN:
    raise ValueError("DISCORD_TOKEN is missing. Please set it in your .env file.")
if not GOOGLE_JSON_PATH:
    raise ValueError("GOOGLE_SERVICE_ACCOUNT_JSON is missing. Please set it in your .env file.")

# Google Sheets setup
scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
creds = ServiceAccountCredentials.from_json_keyfile_name(GOOGLE_JSON_PATH, scope)
client = gspread.authorize(creds)

# Open the Google Sheet by key if provided, otherwise leave disconnected
sheet = None
if GOOGLE_SHEET_KEY:
    try:
        sheet = client.open_by_key(GOOGLE_SHEET_KEY).sheet1
    except Exception as e:
        print("WARNING: Could not open Google Sheet:", e)
        sheet = None


def ensure_total_points_formula() -> None:
    """Ensure column H has an ARRAYFORMULA that sums columns B..G for each row."""
    if not sheet:
        return
    try:
        header = sheet.row_values(1)
        # Place header if missing
        if len(header) < 8 or (len(header) >= 8 and header[7].strip().lower() != "total points"):
            # Extend headers minimally
            current_headers = header + [""] * (8 - len(header))
            current_headers[0] = current_headers[0] or "Members List"
            current_headers[7] = "Total points"
            sheet.update('A1', [current_headers[:8]])

        # Arrayformula in H1 to auto-sum B..G for each populated A cell
        array_formula = (
            '=ARRAYFORMULA({"Total points"; IF(ROW(B:B)=1, "", '
            'IF(LEN(A:A)=0, "", N(B:B)+N(C:C)+N(D:D)+N(E:E)+N(F:F)+N(G:G)))})'
        )
        sheet.update('H1', [[array_formula]])
    except Exception as e:
        print("WARNING: Could not set ARRAYFORMULA:", e)


async def sync_role_members_to_sheet(role_name: str) -> int:
    """Reconcile sheet with members having role_name.
    - Preserves existing row data for retained members
    - Adds new members as blank rows (except name)
    - Removes rows for members who lost the role
    - Sorts by Total points (H) descending
    Returns number of members written.
    """
    if not sheet:
        return 0
    # Collect target members across all guilds
    target_names = set()
    for guild in bot.guilds:
        role = next((r for r in guild.roles if r.name.lower() == role_name.lower()), None)
        if not role:
            continue
        # Fetch ALL members from API (includes offline). Requires Server Members Intent enabled in portal.
        members = []
        try:
            async for member in guild.fetch_members(limit=None):
                members.append(member)
        except Exception:
            # Fallback to cached members if intent not enabled
            members = list(guild.members)
        role_holders = [m for m in members if role in getattr(m, 'roles', [])]
        if not role_holders:
            # Try gateway chunk to populate cache then read role.members
            try:
                await guild.chunk(cache=True)
                role_holders = list(role.members)
            except Exception:
                pass
        # Diagnostics
        try:
            print(
                "SYNC DIAG:",
                {
                    "guild": str(guild),
                    "member_count": getattr(guild, "member_count", None),
                    "fetched_count": len(members),
                    "role_cached_count": len(role.members),
                    "matched_count": len(role_holders),
                    "role_name": role.name,
                },
            )
        except Exception:
            pass
        if not role_holders:
            print("INFO: No role holders returned after fetch+chunk. Check intent & bot permissions.")
        target_names.update(m.display_name for m in role_holders)

    # Read existing table
    all_values = sheet.get_all_values()
    header = all_values[0] if all_values else []
    data_rows = all_values[1:] if len(all_values) > 1 else []
    num_cols = max(len(header), 8)

    # Build lookup by current member name (column A)
    name_to_row = {}
    for row in data_rows:
        key = (row[0].strip() if len(row) > 0 else "")
        if key:
            # Normalize row to num_cols
            normalized = list(row) + [""] * (num_cols - len(row))
            name_to_row[key] = normalized[:num_cols]

    # Build new ordered rows (keep existing data where possible)
    ordered_names = sorted(target_names)
    new_rows = []
    for name in ordered_names:
        if name in name_to_row:
            new_rows.append(name_to_row[name])
        else:
            blank = [""] * num_cols
            blank[0] = name
            new_rows.append(blank)

    # Write reconciled block starting at A2
    try:
        if new_rows:
            sheet.update('A2', new_rows)
        # Clear any leftover old rows below
        old_len = len(data_rows)
        new_len = len(new_rows)
        if old_len > new_len:
            clear_from = 2 + new_len
            clear_to = 1 + old_len
            sheet.batch_clear([f'A{clear_from}:H{clear_to}'])
        # Ensure formula and then sort by Total points desc (H = 8)
        ensure_total_points_formula()
        try:
            sheet.sort((8, 'des'))
        except Exception as e:
            print("WARNING: Sort failed:", e)
    except Exception as e:
        print("WARNING: Failed updating sheet with members:", e)

    return len(new_rows)

# Discord setup
intents = discord.Intents.default()
intents.guilds = True
intents.members = True  # Required to fetch all guild members for offline sync

bot = discord.Client(
    intents=intents,
    member_cache_flags=discord.MemberCacheFlags.all(),
    chunk_guilds_at_startup=True,
)
tree = app_commands.CommandTree(bot)

@bot.event
async def on_ready():
    try:
        # Sync commands per-guild for immediate availability
        for guild in bot.guilds:
            await tree.sync(guild=guild)
        print(f"Logged in as {bot.user} - slash commands synced to {len(bot.guilds)} guild(s)")
    except Exception as e:
        print("WARNING: Failed to sync commands:", e)

    # Kick off background auto-sync task
    if sheet:
        ensure_total_points_formula()
        async def loop():
            while True:
                try:
                    count = await sync_role_members_to_sheet(TARGET_ROLE_NAME)
                    if count:
                        ensure_total_points_formula()
                except Exception as e:
                    print("WARNING: Auto-sync failed:", e)
                await asyncio.sleep(SYNC_INTERVAL_SECONDS)
        asyncio.create_task(loop())

@tree.command(name="ping", description="Check bot responsiveness")
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message("Pong! 🏓", ephemeral=True)


@tree.command(name="register", description="Add yourself to the Members List column")
async def register(interaction: discord.Interaction):
    if not sheet:
        await interaction.response.send_message("Google Sheet not connected.", ephemeral=True)
        return
    try:
        display_name = interaction.user.display_name
        # Append only the member name in the first column (Members List)
        sheet.append_row([display_name])
        await interaction.response.send_message("You're registered in the sheet.", ephemeral=True)
    except Exception as e:
        await interaction.response.send_message(f"Error writing to sheet: {e}", ephemeral=True)


@tree.command(name="sync_members", description="Sync members with a specific role into the first column")
@app_commands.describe(role="Role to sync into the sheet")
async def sync_members(interaction: discord.Interaction, role: discord.Role):
    if not sheet:
        await interaction.response.send_message("Google Sheet not connected.", ephemeral=True)
        return

    # Try to get members from the role. Without Server Members Intent, this may be empty.
    role_members = list(role.members)
    if not role_members:
        await interaction.response.send_message(
            "No members were returned by Discord for that role. If your server has many members, you likely need to enable the 'Server Members Intent' for the bot in the Developer Portal.",
            ephemeral=True,
        )
        return

    names = sorted({member.display_name for member in role_members})
    values = [["Members List"]] + [[name] for name in names]
    try:
        sheet.update('A1', values)
        await interaction.response.send_message(f"Synced {len(names)} members to the sheet.", ephemeral=True)
    except Exception as e:
        await interaction.response.send_message(f"Error updating sheet: {e}", ephemeral=True)

bot.run(DISCORD_TOKEN)
