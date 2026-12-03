"""Pyrogram event handlers for 2 GB MTProto media transfers, Drive navigation, deletion, and group sharing."""

from __future__ import annotations

import asyncio
import functools

# Backward compatibility polyfill for Python 3.8 (<3.9 lacks asyncio.to_thread)
if not hasattr(asyncio, "to_thread"):
    async def _compat_to_thread(func, /, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, functools.partial(func, *args, **kwargs))

    asyncio.to_thread = _compat_to_thread
import html
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from pyrogram import Client, filters
from pyrogram.enums import ChatMemberStatus, ChatType, ParseMode
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
import drive_service
from state_manager import state_manager
import url_service
import utils

logger = logging.getLogger(__name__)

# Sequential transfer semaphore to prevent concurrent transfers from exhausting 512 MB RAM / 1.5 GB ephemeral disk on Render Free Tier
TRANSFER_SEMAPHORE = asyncio.Semaphore(config.MAX_CONCURRENT_URL_DOWNLOADS)
_QUEUE_COUNT = 0
_ACTIVE_TRANSFER: Dict[str, Any] = {}
_STOPPED_BATCHES: set[str] = set()
BATCH_MAX_TXT_BYTES = 5 * 1024 * 1024  # 5 MB limit for .txt link files


async def is_authorized_user(client: Client, message: Message) -> bool:
    """Check if user is authorized in private chat or is an admin/owner in group."""
    user = message.from_user
    if not user:
        return False
    if user.id in config.ALLOWED_USER_IDS:
        return True
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        try:
            member = await client.get_chat_member(message.chat.id, user.id)
            if member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR):
                return True
        except Exception as exc:
            logger.debug("Failed to check group member status: %s", exc)
            return False
    return False


def restricted(func: Callable[..., Any]) -> Callable[..., Any]:
    """Decorator to enforce whitelist authorization on private chat handlers."""

    @functools.wraps(func)
    async def wrapper(client: Client, update: Message | CallbackQuery, *args: Any, **kwargs: Any) -> Any:
        user = getattr(update, "from_user", None)
        user_id = user.id if user else None

        # If update is a Message where author is the bot (e.g. delegated from callback),
        # in private chat update.chat.id is the actual human user.
        if isinstance(update, Message) and update.chat and update.chat.type == ChatType.PRIVATE:
            if user and user.is_bot:
                user_id = update.chat.id

        if not user_id or user_id not in config.ALLOWED_USER_IDS:
            user_id_str = str(user_id) if user_id else "Unknown"
            logger.warning("Unauthorized access blocked for user_id=%s", user_id_str)
            if isinstance(update, CallbackQuery):
                await update.answer("❌ Not authorized.", show_alert=True)
            elif isinstance(update, Message):
                await update.reply_text("❌ Not authorized. You are not on the bot's whitelist.")
            return None
        return await func(client, update, *args, **kwargs)

    return wrapper


def build_main_menu(user_id: int, user_first_name: str = "User") -> tuple[str, InlineKeyboardMarkup]:
    """Generate sleek redesigned main dashboard message and inline keyboard."""
    folder_id, folder_name = state_manager.get_upload_folder(user_id)
    text = (
        "☁️ <b>Google Drive MTProto Manager</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"👋 Welcome, <b>{html.escape(user_first_name)}</b>!\n"
        "⚡ <b>Transfer Limit:</b> Up to <b>2,000 MB (2 GB)</b>\n"
        f"📁 <b>Target Folder:</b> <code>{html.escape(folder_name)}</code>\n"
        "🟢 <b>Status:</b> 24/7 Cloud Linked\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💡 <i>Tip: Send media files or paste any public download link to upload to Drive.</i>\n"
        "<i>In groups, Admins can use <code>/getfile</code> to share files from Drive!</i>"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📁 Browse Drive", callback_data="nav:root"),
                InlineKeyboardButton("📂 Change Folder", callback_data="nav:select_mode:root"),
            ],
            [
                InlineKeyboardButton("🔗 Download from URL", callback_data="act:url_prompt"),
                InlineKeyboardButton("📦 Batch .txt / Links", callback_data="act:batch_prompt"),
            ],
            [
                InlineKeyboardButton("➕ Create Folder", callback_data="act:mkdir"),
                InlineKeyboardButton("🗂️ Folder Hierarchy", callback_data="act:folders"),
            ],
            [
                InlineKeyboardButton("🔎 Search Files", callback_data="act:search"),
                InlineKeyboardButton("🗑 Delete Items", callback_data="act:delete_menu"),
            ],
            [
                InlineKeyboardButton("📊 System Status", callback_data="act:status"),
                InlineKeyboardButton("📤 Group Sharing Info", callback_data="act:group_info"),
            ],
            [
                InlineKeyboardButton("📖 Help & Guide", callback_data="act:help"),
            ],
        ]
    )
    return text, keyboard


def build_folder_browser_keyboard(
    folder_id: str,
    parent_id: Optional[str],
    folders: List[dict[str, Any]],
    files: List[dict[str, Any]],
    page: int = 0,
    is_select_mode: bool = False,
    items_per_page: int = 6,
    folder_name: Optional[str] = None,
    parent_name: Optional[str] = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build an interactive paginated folder browser with direct delete buttons."""
    total_folders = len(folders)
    total_files = len(files)
    all_items = [(True, f) for f in folders] + [(False, f) for f in files]

    total_pages = max(1, (len(all_items) + items_per_page - 1) // items_per_page)
    page = max(0, min(page, total_pages - 1))
    start_idx = page * items_per_page
    page_items = all_items[start_idx : start_idx + items_per_page]

    buttons: List[List[InlineKeyboardButton]] = []

    if is_select_mode:
        buttons.append(
            [InlineKeyboardButton("✅ Set THIS folder as Upload Destination", callback_data=f"sel:{folder_id}")]
        )
        buttons.append(
            [InlineKeyboardButton("➕ Create New Folder", callback_data=f"act:mkdir:{folder_id}:1")]
        )
        if parent_id and parent_id != folder_id:
            back_lbl = (
                utils.truncate_button_text(f"🔙 Back to Parent ({parent_name})", 34)
                if parent_name
                else "🔙 Back to Parent Folder"
            )
            buttons.append(
                [InlineKeyboardButton(back_lbl, callback_data=f"nav:sel_mode:{parent_id}")]
            )

    for is_folder, item in page_items:
        item_name = item.get("name", "Untitled")
        item_id = item.get("id")
        if is_folder:
            label = utils.truncate_button_text(f"📁 {item_name}", 26)
            cb = f"nav:sel_mode:{item_id}" if is_select_mode else f"nav:{item_id}"
            if is_select_mode:
                buttons.append([InlineKeyboardButton(label, callback_data=cb)])
            else:
                buttons.append([
                    InlineKeyboardButton(label, callback_data=cb),
                    InlineKeyboardButton("🗑", callback_data=f"del:ask:{item_id}"),
                ])
        else:
            size_str = utils.format_file_size(int(item.get("size", 0)))
            label = utils.truncate_button_text(f"📄 {item_name} ({size_str})", 26)
            web_link = item.get("webViewLink") or drive_service.default_drive_service.build_drive_link(item_id)
            buttons.append([
                InlineKeyboardButton(label, url=web_link),
                InlineKeyboardButton("🗑", callback_data=f"del:ask:{item_id}"),
            ])

    nav_row: List[InlineKeyboardButton] = []
    if page > 0:
        prev_cb = f"page:{folder_id}:{page - 1}:{'1' if is_select_mode else '0'}"
        nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=prev_cb))
    if total_pages > 1:
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="noop"))
    if page < total_pages - 1:
        next_cb = f"page:{folder_id}:{page + 1}:{'1' if is_select_mode else '0'}"
        nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=next_cb))

    if nav_row:
        buttons.append(nav_row)

    if is_select_mode and folder_id != config.DRIVE_FOLDER_ID:
        buttons.append([InlineKeyboardButton("📂 Root Folder", callback_data="nav:select_mode:root")])

    bottom_row: List[InlineKeyboardButton] = []
    if not is_select_mode and parent_id and parent_id != folder_id:
        bottom_row.append(InlineKeyboardButton("⬆️ Up", callback_data=f"nav:{parent_id}"))

    bottom_row.append(InlineKeyboardButton("🔄 Refresh", callback_data=f"refresh:{folder_id}:{'1' if is_select_mode else '0'}"))
    if is_select_mode:
        bottom_row.append(InlineKeyboardButton("📁 Folder Options", callback_data="act:folder_options"))
    bottom_row.append(InlineKeyboardButton("🏠 Menu", callback_data="menu:main"))
    buttons.append(bottom_row)

    mode_title = "📂 <b>Select Upload Destination Folder:</b>" if is_select_mode else "📁 <b>Drive Browser:</b>"
    curr_disp = f"\n📁 <b>Current:</b> <code>{html.escape(folder_name)}</code>" if folder_name else ""
    text = (
        f"{mode_title}{curr_disp}\n\n"
        f"Folders: {total_folders} | Files: {total_files}\n"
        f"Page {page + 1} of {total_pages}"
    )
    return text, InlineKeyboardMarkup(buttons)


# ---------------- COMMAND HANDLERS ---------------- #

@restricted
async def start_command(client: Client, message: Message) -> None:
    """Handle /start command."""
    first_name = message.from_user.first_name if message.from_user else "User"
    text, keyboard = build_main_menu(message.from_user.id, first_name)
    await message.reply_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)


@restricted
async def help_command(client: Client, message: Message) -> None:
    """Handle /help command."""
    help_text = (
        "📖 <b>Google Drive 2 GB Bot — Command Guide</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "<b>Direct Large File Transfers (up to 2,000 MB):</b>\n"
        "• Forward or upload any Document, Video, or Audio.\n"
        "• Paste any public download link (or use /url &lt;link&gt;).\n"
        "• Real-time progress updates with speed and ETA.\n"
        "• Auto cleanup immediately after Drive confirmation.\n\n"
        "<b>Private Chat Commands:</b>\n"
        "• /start — Open main dashboard menu\n"
        "• /url or /download &lt;link&gt; — Download from a public file link directly to Drive\n"
        "• /batch or /grouplink — Batch upload all links from a <code>.txt</code> file or multi-link message\n"
        "• /list or /browse — Explore Drive folders & files\n"
        "• /folders or /folder — View folder hierarchy & structure\n"
        "• /setfolder &lt;name&gt; — Pick destination folder for your uploads\n"
        "• /mkdir &lt;folder_name&gt; — Create a new folder\n"
        "• /search &lt;keyword&gt; — Search files inside Drive\n"
        "• /delete &lt;keyword&gt; — Select files or folders to move to Trash\n"
        "• /status — Check bot health, MTProto and Drive status\n"
        "• /settoken — Hot-reload Google Drive OAuth token\n"
        "• /cancel — Cancel any active interactive prompt\n\n"
        "<b>Group & Search Commands:</b>\n"
        "• /getfile &lt;keyword&gt; [target] — Fetch file from Drive and post to this chat, group, or channel\n"
        "• /link or /links &lt;keyword&gt; — Search & post direct Google Drive file link\n"
        "• Reply with /upload or /save — Save any group file into Drive\n"
        "━━━━━━━━━━━━━━━━━━━━"
    )
    await message.reply_text(help_text, parse_mode=ParseMode.HTML)


@restricted
async def status_command(client: Client, message: Message) -> None:
    """Handle /status command."""
    status_msg = await message.reply_text("🔍 Checking system status...")
    drive_connected = False
    root_name = "Unavailable"
    try:
        root_meta = await asyncio.to_thread(drive_service.default_drive_service.get_root_folder)
        root_name = root_meta.get("name", "Unknown")
        drive_connected = True
    except Exception as drive_exc:
        logger.warning("Drive not connected in status check: %s", drive_exc)
        root_name = "⚠️ Disconnected (Token Expired)"

    target_id, target_name = state_manager.get_upload_folder(message.from_user.id)
    dl_size = sum(f.stat().st_size for f in config.DOWNLOADS_DIR.glob("**/*") if f.is_file())

    try:
        import yt_dlp
        ytdlp_ver = getattr(getattr(yt_dlp, "version", None), "__version__", "Installed")
        ytdlp_line = f"⚡ <b>Media Extractor (yt-dlp):</b> v{ytdlp_ver}\n"
    except ImportError:
        ytdlp_line = "⚠️ <b>Media Extractor (yt-dlp):</b> Not installed\n"

    git_line = ""
    try:
        import subprocess
        commit_hash = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(config.BASE_DIR),
            text=True,
            timeout=2.0
        ).strip()
        if commit_hash:
            git_line = f"🔖 <b>Git Version:</b> <code>{html.escape(commit_hash)}</code>\n"
    except Exception:
        git_line = ""

    import sys
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    py_line = f"🐍 <b>Python Runtime:</b> v{py_ver}" + (" <i>(⚠️ Python 3.10+ needed for modern yt-dlp)</i>\n" if sys.version_info < (3, 9) else "\n")

    drive_status_line = (
        f"🟢 <b>Google Drive API:</b> Connected\n📁 <b>Drive Root Folder:</b> <code>{html.escape(root_name)}</code>\n"
        if drive_connected
        else "🔴 <b>Google Drive API:</b> Disconnected (Token Expired)\n💡 <i>Send /settoken to re-authenticate</i>\n"
    )

    text = (
        "📊 <b>System & Service Status</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "🟢 <b>MTProto Protocol:</b> Connected (2 GB Support Active)\n"
        f"{git_line}"
        f"{py_line}"
        f"{drive_status_line}"
        f"{ytdlp_line}"
        f"📌 <b>Active Upload Destination:</b> <code>{html.escape(target_name)}</code>\n"
        f"💾 <b>Local Cache Usage:</b> {utils.format_file_size(dl_size)}\n"
        "━━━━━━━━━━━━━━━━━━━━"
    )
    await status_msg.edit_text(text, parse_mode=ParseMode.HTML)


@restricted
async def list_command(client: Client, message: Message) -> None:
    """Handle /list and /browse commands."""
    wait_msg = await message.reply_text("📂 Loading folder contents...")
    target_id, _ = state_manager.get_upload_folder(message.from_user.id)
    try:
        folders, files = await asyncio.to_thread(drive_service.default_drive_service.list_children, target_id)
        text, markup = build_folder_browser_keyboard(
            folder_id=target_id,
            parent_id=None,
            folders=folders,
            files=files,
            page=0,
            is_select_mode=False,
        )
        await wait_msg.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
    except Exception as exc:
        logger.exception("Failed to list folder: %s", exc)
        await wait_msg.edit_text(f"❌ <b>Error loading folder:</b> {html.escape(str(exc))}", parse_mode=ParseMode.HTML)


@restricted
async def delete_command(client: Client, message: Message) -> None:
    """Handle /delete command to safely trash files or folders."""
    parts = message.text.split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        query = parts[1].strip()
        status_msg = await message.reply_text(f"🔍 Searching files to delete matching '<b>{html.escape(query)}</b>'...", parse_mode=ParseMode.HTML)
        try:
            matched = await asyncio.to_thread(drive_service.default_drive_service.search_files, query)
            if not matched:
                await status_msg.edit_text(f"❌ No files found matching '<b>{html.escape(query)}</b>'.", parse_mode=ParseMode.HTML)
                return

            buttons = []
            for f in matched[:6]:
                f_size = utils.format_file_size(int(f.get("size", 0)))
                label = utils.truncate_button_text(f"🗑 {f['name']} ({f_size})", 32)
                buttons.append([InlineKeyboardButton(label, callback_data=f"del:ask:{f['id']}")])
            buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="grp_cancel")])

            await status_msg.edit_text(
                f"🗑 <b>Found {len(matched)} matching file(s).</b>\nSelect the item you want to move to Trash:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.exception("Failed to search for delete: %s", exc)
            await status_msg.edit_text(f"❌ Error: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
    else:
        target_id, target_name = state_manager.get_upload_folder(message.from_user.id)
        wait_msg = await message.reply_text(f"🗑 <b>Loading items in {html.escape(target_name)} to delete...</b>", parse_mode=ParseMode.HTML)
        try:
            folders, files = await asyncio.to_thread(drive_service.default_drive_service.list_children, target_id)
            text, markup = build_folder_browser_keyboard(
                folder_id=target_id,
                parent_id=None,
                folders=folders,
                files=files,
                page=0,
                is_select_mode=False,
            )
            await wait_msg.edit_text(
                f"🗑 <b>Select any item to delete by clicking the 🗑 button:</b>\n\n{text}",
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.exception("Failed to load delete browser: %s", exc)
            await wait_msg.edit_text(f"❌ Error: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)


def build_folder_options_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Build the Active Upload Destination / Folder Options panel."""
    target_id, target_name = state_manager.get_upload_folder(user_id)
    target_link = drive_service.default_drive_service.build_drive_link(target_id)
    buttons = [
        [InlineKeyboardButton("📂 Change Folder", callback_data="nav:select_mode:root")],
        [InlineKeyboardButton("📁 Browse Files", callback_data=f"nav:{target_id}")],
        [InlineKeyboardButton("🗂️ View Full Hierarchy", callback_data="act:folders")],
        [InlineKeyboardButton("➕ Create New Folder", callback_data=f"act:mkdir:{target_id}:0")],
        [InlineKeyboardButton("🏠 Main Menu", callback_data="menu:main")],
    ]
    text = (
        "📁 <b>Active Upload Destination Folder</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📂 <b>Folder Name:</b> <code>{html.escape(target_name)}</code>\n"
        f"🆔 <b>Folder ID:</b> <code>{target_id}</code>\n"
        f"🔗 <a href='{target_link}'>Open in Google Drive</a>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "⚡ <i>All files sent to the bot in private chat will be saved here.</i>"
    )
    return text, InlineKeyboardMarkup(buttons)


@restricted
async def folders_command(client: Client, message: Message) -> None:
    """Handle /folders and /folder commands."""
    cmd_parts = message.text.split(maxsplit=1)
    cmd = cmd_parts[0].lower().lstrip("/")
    target_id, target_name = state_manager.get_upload_folder(message.from_user.id)

    # If user ran /folder (singular) without argument:
    if cmd == "folder" and len(cmd_parts) == 1:
        text, markup = build_folder_options_view(message.from_user.id)
        await message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        return

    # If user ran /folders or /folder hierarchy
    wait_msg = await message.reply_text("🗂️ Scanning Google Drive folder hierarchy...")
    try:
        tree = await asyncio.to_thread(drive_service.default_drive_service.get_folder_tree)
        lines = [
            "🗂️ <b>Google Drive Folder Hierarchy</b>",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        buttons = []
        folder_btn_row = []

        for item in tree:
            name = item["name"]
            depth = item["depth"]
            item_id = item["id"]
            if depth == 0:
                is_current = item_id == target_id
                marker = " 👈 <i>(Active)</i>" if is_current else ""
                lines.append(f"📁 <b>{html.escape(name)}</b> <i>(Root)</i>{marker}")
            else:
                indent = "   " * (depth - 1)
                is_current = item_id == target_id
                marker = " 👈 <b>(Active)</b>" if is_current else ""
                lines.append(f"{indent}└── 📁 <code>{html.escape(name)}</code>{marker}")

                btn_label = utils.truncate_button_text(f"📁 {name}", 20)
                folder_btn_row.append(InlineKeyboardButton(btn_label, callback_data=f"nav:{item_id}"))
                if len(folder_btn_row) == 2:
                    buttons.append(folder_btn_row)
                    folder_btn_row = []

        if folder_btn_row:
            buttons.append(folder_btn_row)

        lines.append("━━━━━━━━━━━━━━━━━━━━")
        lines.append(f"📌 <b>Active Upload Target:</b> <code>{html.escape(target_name)}</code>")
        lines.append("💡 <i>Click any folder button to explore or change target:</i>")

        if target_id != config.DRIVE_FOLDER_ID:
            try:
                parent_info = await asyncio.to_thread(drive_service.default_drive_service.get_parent_folder, target_id)
                if parent_info:
                    p_name = parent_info.get("name", "Parent")
                    p_id = parent_info.get("id")
                    buttons.append([
                        InlineKeyboardButton(f"🔙 Set Parent Target ({p_name})", callback_data=f"sel:{p_id}")
                    ])
            except Exception as p_err:
                logger.debug("Could not resolve parent for hierarchy back button: %s", p_err)

        buttons.append([
            InlineKeyboardButton("📂 Set Target Folder", callback_data="nav:select_mode:root"),
            InlineKeyboardButton("➕ New Folder", callback_data="act:mkdir"),
        ])
        buttons.append([
            InlineKeyboardButton("📁 Folder Options", callback_data="act:folder_options"),
            InlineKeyboardButton("🏠 Main Menu", callback_data="menu:main"),
        ])

        await wait_msg.edit_text(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.exception("Failed to load folder hierarchy: %s", exc)
        await wait_msg.edit_text(f"❌ <b>Error loading hierarchy:</b> {html.escape(str(exc))}", parse_mode=ParseMode.HTML)


@restricted
async def setfolder_command(client: Client, message: Message) -> None:
    """Handle /setfolder command."""
    parts = message.text.split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        query = parts[1].strip()
        wait_msg = await message.reply_text(f"🔍 Searching for folder '<b>{html.escape(query)}</b>'...", parse_mode=ParseMode.HTML)
        try:
            matched = await asyncio.to_thread(drive_service.default_drive_service.search_folders, query)
            if not matched:
                buttons = [
                    [InlineKeyboardButton(utils.truncate_button_text(f"➕ Create '{query}' Folder", 32), callback_data="act:mkdir")],
                    [InlineKeyboardButton("📂 Browse All Folders", callback_data="nav:select_mode:root")],
                    [
                        InlineKeyboardButton("📁 Folder Options", callback_data="act:folder_options"),
                        InlineKeyboardButton("🏠 Main Menu", callback_data="menu:main"),
                    ],
                ]
                await wait_msg.edit_text(
                    f"❌ No folder found matching '<b>{html.escape(query)}</b>'.\n\n"
                    "You can create it now or select from existing folders:",
                    reply_markup=InlineKeyboardMarkup(buttons),
                    parse_mode=ParseMode.HTML,
                )
                return

            if len(matched) == 1:
                target_folder = matched[0]
                target_id = target_folder["id"]
                target_name = target_folder.get("name", "Folder")
                state_manager.set_upload_folder(message.from_user.id, target_id, target_name)
                buttons = [
                    [InlineKeyboardButton(utils.truncate_button_text(f"📁 Browse {target_name}", 32), callback_data=f"nav:{target_id}")],
                    [
                        InlineKeyboardButton("📁 Folder Options", callback_data="act:folder_options"),
                        InlineKeyboardButton("🏠 Main Menu", callback_data="menu:main"),
                    ],
                ]
                await wait_msg.edit_text(
                    f"✅ <b>Upload Destination Set!</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"📁 <b>Folder:</b> <code>{html.escape(target_name)}</code>\n"
                    f"🆔 <b>ID:</b> <code>{target_id}</code>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    "All your future uploads will be saved directly into this folder.",
                    reply_markup=InlineKeyboardMarkup(buttons),
                    parse_mode=ParseMode.HTML,
                )
            else:
                buttons = []
                for f in matched[:6]:
                    label = utils.truncate_button_text(f"📁 {f['name']}", 30)
                    buttons.append([InlineKeyboardButton(label, callback_data=f"sel:{f['id']}")])
                buttons.append([InlineKeyboardButton("📂 Browse All Folders", callback_data="nav:select_mode:root")])
                buttons.append([
                    InlineKeyboardButton("📁 Folder Options", callback_data="act:folder_options"),
                    InlineKeyboardButton("❌ Cancel", callback_data="grp_cancel"),
                ])
                await wait_msg.edit_text(
                    f"📂 <b>Found {len(matched)} matching folders.</b>\nSelect one to set as your upload destination:",
                    reply_markup=InlineKeyboardMarkup(buttons),
                    parse_mode=ParseMode.HTML,
                )
        except Exception as exc:
            logger.exception("Failed to search folder: %s", exc)
            await wait_msg.edit_text(f"❌ Error searching folder: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
    else:
        wait_msg = await message.reply_text("📂 Opening folder selection...")
        root_id = config.DRIVE_FOLDER_ID
        try:
            folders, files = await asyncio.to_thread(drive_service.default_drive_service.list_children, root_id)
            root_meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, root_id)
            text, markup = build_folder_browser_keyboard(
                folder_id=root_id,
                parent_id=None,
                folders=folders,
                files=files,
                page=0,
                is_select_mode=True,
                folder_name=root_meta.get("name", "Root"),
            )
            await wait_msg.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as exc:
            logger.exception("Failed to open folder selection: %s", exc)
            await wait_msg.edit_text(f"❌ <b>Error:</b> {html.escape(str(exc))}", parse_mode=ParseMode.HTML)


def _build_mkdir_prompt(
    parent_id: str,
    parent_name: str,
    from_select_mode: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build prompt text and return navigation buttons for new folder creation."""
    buttons: List[List[InlineKeyboardButton]] = []
    if from_select_mode:
        short_parent = utils.truncate_button_text(parent_name, 22)
        buttons.append(
            [InlineKeyboardButton(f"🔙 Back to {short_parent}", callback_data=f"nav:sel_mode:{parent_id}")]
        )
    buttons.append([
        InlineKeyboardButton("📁 Folder Options", callback_data="act:folder_options"),
        InlineKeyboardButton("🏠 Main Menu", callback_data="menu:main"),
    ])
    text = (
        f"📝 Please send the name for the new folder inside <code>{html.escape(parent_name)}</code>.\n\n"
        "<i>Send /cancel or use a button below to return:</i>"
    )
    return text, InlineKeyboardMarkup(buttons)


async def _create_folder_and_reply(
    message: Message,
    folder_name: str,
    parent_id: str,
    parent_name: str,
    from_select_mode: bool = False,
) -> None:
    """Create a Drive folder inside parent_id and present post-creation navigation options."""
    wait_msg = await message.reply_text(
        f"⏳ Creating folder '<b>{html.escape(folder_name)}</b>' in <code>{html.escape(parent_name)}</code>...",
        parse_mode=ParseMode.HTML,
    )
    try:
        created = await asyncio.to_thread(drive_service.default_drive_service.create_folder, folder_name, parent_id)
        link = created.get("webViewLink") or drive_service.default_drive_service.build_drive_link(created["id"])
        created_id = created["id"]
        short_name = utils.truncate_button_text(folder_name, 20)
        short_parent = utils.truncate_button_text(parent_name, 20)

        buttons = [
            [InlineKeyboardButton("🎯 Set as Upload Target", callback_data=f"sel:{created_id}")],
        ]
        if from_select_mode:
            buttons.append([InlineKeyboardButton(f"📂 Open '{short_name}' in Picker", callback_data=f"nav:sel_mode:{created_id}")])
            buttons.append([InlineKeyboardButton(f"🔙 Back to {short_parent}", callback_data=f"nav:sel_mode:{parent_id}")])
        else:
            buttons.append([InlineKeyboardButton(f"📁 Browse {short_name}", callback_data=f"nav:{created_id}")])
            buttons.append([InlineKeyboardButton("📂 Change Folder", callback_data=f"nav:sel_mode:{parent_id}")])

        buttons.append([
            InlineKeyboardButton("📁 Folder Options", callback_data="act:folder_options"),
            InlineKeyboardButton("🏠 Main Menu", callback_data="menu:main"),
        ])
        await wait_msg.edit_text(
            f"✅ Folder <b>{html.escape(folder_name)}</b> created successfully in <b>{html.escape(parent_name)}</b>!\n\n"
            f"🔗 <a href='{link}'>View in Google Drive</a>",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.exception("Failed to create folder: %s", exc)
        err_buttons: List[List[InlineKeyboardButton]] = []
        if from_select_mode:
            err_buttons.append([InlineKeyboardButton("🔙 Return to Folder Selection", callback_data=f"nav:sel_mode:{parent_id}")])
        err_buttons.append([
            InlineKeyboardButton("📁 Folder Options", callback_data="act:folder_options"),
            InlineKeyboardButton("🏠 Main Menu", callback_data="menu:main"),
        ])
        await wait_msg.edit_text(
            f"❌ <b>Failed to create folder:</b> {html.escape(str(exc))}",
            reply_markup=InlineKeyboardMarkup(err_buttons),
            parse_mode=ParseMode.HTML,
        )


@restricted
async def mkdir_command(client: Client, message: Message) -> None:
    """Handle /mkdir command."""
    target_id, target_name = state_manager.get_upload_folder(message.from_user.id)
    parts = message.text.split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        await _create_folder_and_reply(message, parts[1].strip(), target_id, target_name, from_select_mode=False)
    else:
        state_manager.set_user_action(
            message.from_user.id,
            "awaiting_folder_name",
            {"parent_id": target_id, "parent_name": target_name, "from_select_mode": False},
        )
        text, markup = _build_mkdir_prompt(target_id, target_name, from_select_mode=False)
        await message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)


@restricted
async def search_command(client: Client, message: Message) -> None:
    """Handle /search command."""
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        state_manager.set_user_action(message.from_user.id, "awaiting_search_query")
        await message.reply_text("🔎 Please type the filename or keyword to search for, or /cancel to abort:")
        return

    query = parts[1].strip()
    wait_msg = await message.reply_text(f"🔍 Searching for '<b>{html.escape(query)}</b>'...", parse_mode=ParseMode.HTML)
    try:
        matched = await asyncio.to_thread(drive_service.default_drive_service.search_files, query)
        if not matched:
            await wait_msg.edit_text(f"🔍 No files found matching '<b>{html.escape(query)}</b>'.", parse_mode=ParseMode.HTML)
            return

        lines = [f"🔍 <b>Found {len(matched)} file(s) matching '{html.escape(query)}':</b>\n"]
        for f in matched[:10]:
            size_str = utils.format_file_size(int(f.get("size", 0)))
            link = f.get("webViewLink") or drive_service.default_drive_service.build_drive_link(f["id"])
            lines.append(f"• <a href='{link}'><b>{html.escape(f['name'])}</b></a> ({size_str})")

        if len(matched) > 10:
            lines.append(f"\n<i>...and {len(matched) - 10} more files</i>")

        await wait_msg.edit_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    except Exception as exc:
        logger.exception("Search failed: %s", exc)
        await wait_msg.edit_text(f"❌ <b>Search error:</b> {html.escape(str(exc))}", parse_mode=ParseMode.HTML)


@restricted
async def cancel_command(client: Client, message: Message) -> None:
    """Handle /cancel command."""
    state_manager.clear_user_action(message.from_user.id)
    await message.reply_text("✅ Action cancelled.")


@restricted
async def reloadcommands_command(client: Client, message: Message) -> None:
    """Manually re-register command menu across all scopes with Telegram."""
    wait_msg = await message.reply_text("🔄 <b>Refreshing bot commands with Telegram...</b>", parse_mode=ParseMode.HTML)
    try:
        import bot
        await bot.set_menu_commands(client)
        await wait_msg.edit_text(
            "✅ <b>Bot commands re-registered successfully!</b>\n\n"
            "All 16 commands have been pushed to Telegram for private chats.\n"
            "💡 <i>Tip: If your Telegram app still displays the old menu, force-close or restart Telegram to refresh its local menu cache.</i>",
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.exception("Failed to re-register bot commands: %s", exc)
        await wait_msg.edit_text(f"❌ <b>Error:</b> {html.escape(str(exc))}", parse_mode=ParseMode.HTML)


@restricted
async def settoken_command(client: Client, message: Message) -> None:
    """Hot-reload Google Drive OAuth token from message text or attached token.json document."""
    raw_content = ""
    if message.reply_to_message and message.reply_to_message.document:
        doc = message.reply_to_message.document
        if doc.file_name and "token" in doc.file_name.lower():
            downloaded = await message.reply_to_message.download(in_memory=True)
            raw_content = bytes(downloaded.getbuffer()).decode("utf-8")
    elif message.document and message.document.file_name and "token" in message.document.file_name.lower():
        downloaded = await message.download(in_memory=True)
        raw_content = bytes(downloaded.getbuffer()).decode("utf-8")
    else:
        parts = message.text.split(maxsplit=1)
        if len(parts) > 1 and parts[1].strip():
            raw_content = parts[1].strip()

    if not raw_content:
        await message.reply_text(
            "🔑 <b>Google Drive Token Updater:</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "• Send <code>/settoken &lt;token_json&gt;</code>\n"
            "• Or send <code>token.json</code> as a file and reply with <code>/settoken</code>.\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 <i>This will hot-reload your Drive connection immediately without restarting Render.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    try:
        token_data = json.loads(raw_content)
        if "token" not in token_data and "refresh_token" not in token_data:
            raise ValueError("JSON does not appear to be a valid Google OAuth token (missing 'token' or 'refresh_token').")

        # Save to token.json and update environment variable
        os.environ["TOKEN_JSON_CONTENT"] = json.dumps(token_data)
        with open(config.TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(json.dumps(token_data, indent=2))

        # Re-authenticate Drive service
        drive_service.default_drive_service._creds = None
        drive_service.default_drive_service._service = None
        root = await asyncio.to_thread(drive_service.default_drive_service.get_root_folder)

        await message.reply_text(
            "✅ <b>Google Drive Connected Successfully!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📁 <b>Root Folder:</b> <code>{html.escape(root.get('name', 'Root'))}</code>\n"
            f"🆔 <b>Folder ID:</b> <code>{html.escape(root.get('id', ''))}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "🎉 <i>All uploads and Drive browsing features are now fully active!</i>",
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        logger.exception("Failed to update token: %s", exc)
        await message.reply_text(
            f"❌ <b>Token Activation Failed:</b>\n\n<code>{html.escape(str(exc))}</code>",
            parse_mode=ParseMode.HTML,
        )


# ---------------- GROUP SHARING COMMANDS ---------------- #

def _normalize_chat_target(token: str, require_strict_chat_id: bool = True) -> Optional[str | int]:
    """Validate and normalize a target chat username or numeric ID.

    If require_strict_chat_id is True (e.g. when no 'to' separator is used),
    numeric IDs must start with '-' to avoid treating filename digits as chat targets.
    """
    token = token.strip()
    if not token:
        return None

    # Telegram public username: @channel, @group, @user
    if re.match(r"^@[a-zA-Z0-9_]{3,32}$", token):
        return token

    # Telegram negative supergroup/channel/group ID (-100... or -...)
    if re.match(r"^-100\d{9,13}$|^-?\d{6,14}$", token):
        if require_strict_chat_id and not token.startswith("-"):
            return None
        try:
            return int(token)
        except ValueError:
            return None

    return None


def parse_getfile_query_and_target(raw_args: str) -> tuple[str, Optional[str | int]]:
    """Parse search query and optional target chat/channel from /getfile arguments.

    Supported patterns:
      - /getfile <filename>
      - /getfile <filename> to @target
      - /getfile <filename> @target
      - /getfile <filename> to -1001234567890
      - /getfile <filename> -1001234567890
      - /getfile <filename> to 123456789
    """
    raw = raw_args.strip()
    if not raw:
        return "", None

    # 1. Explicit ' to ' separator (e.g. /getfile Document.pdf to @channel)
    if " to " in raw.lower():
        parts = re.split(r"\s+to\s+", raw, flags=re.IGNORECASE)
        if len(parts) >= 2:
            potential_target = parts[-1].strip()
            potential_query = " to ".join(parts[:-1]).strip()
            target = _normalize_chat_target(potential_target, require_strict_chat_id=False)
            if target is not None and potential_query:
                return potential_query, target

    # 2. Trailing target without 'to' (e.g. /getfile Document.pdf @channel or -1001234567890)
    parts = raw.split()
    if len(parts) >= 2:
        potential_target = parts[-1].strip()
        target = _normalize_chat_target(potential_target, require_strict_chat_id=True)
        if target is not None:
            query = " ".join(parts[:-1]).strip()
            if query:
                return query, target

    return raw, None


async def getfile_command(client: Client, message: Message) -> None:
    """Handle /getfile command in groups, channels, or private chat with cross-chat delivery."""
    if not await is_authorized_user(client, message):
        await message.reply_text("❌ Only group Admins or authorized users can retrieve files from Drive.")
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text(
            "💡 <b>Usage:</b> <code>/getfile &lt;filename or keyword&gt; [target_chat]</code>\n\n"
            "<b>Examples:</b>\n"
            "• <code>/getfile Constitution</code> <i>(deliver to this chat)</i>\n"
            "• <code>/getfile Constitution @mychannel</code> <i>(deliver to channel/group)</i>\n"
            "• <code>/getfile Report to -1001234567890</code> <i>(deliver to chat ID)</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    raw_args = parts[1].strip()
    query, target = parse_getfile_query_and_target(raw_args)

    if not query:
        await message.reply_text("❌ Please specify a file name or keyword to search.")
        return

    user_id = message.from_user.id if message.from_user else 0

    # Security: Delivering to external chats/channels requires Bot Administrator permissions
    if target is not None and user_id not in config.ALLOWED_USER_IDS:
        await message.reply_text(
            "❌ <b>Access Denied:</b> Delivering files to external chats/channels is restricted to Bot Administrators.",
            parse_mode=ParseMode.HTML,
        )
        return

    target_chat_id = message.chat.id
    target_chat_name = message.chat.title or "this chat"

    # Pre-flight check: verify the target chat is accessible before downloading
    if target is not None:
        status_check = await message.reply_text(
            f"🔎 Checking target chat <code>{html.escape(str(target))}</code>...",
            parse_mode=ParseMode.HTML,
        )
        try:
            chat_obj = await client.get_chat(target)
            target_chat_id = chat_obj.id
            target_chat_name = chat_obj.title or chat_obj.first_name or str(target_chat_id)
            await status_check.delete()
        except Exception as exc:
            await status_check.edit_text(
                f"❌ <b>Target Chat Inaccessible:</b>\n\n<code>{html.escape(str(exc))}</code>\n\n"
                f"💡 <i>Make sure the bot has been added to <code>{html.escape(str(target))}</code> with permissions to post messages.</i>",
                parse_mode=ParseMode.HTML,
            )
            return

    status_msg = await message.reply_text(f"🔍 Searching Drive for '<b>{html.escape(query)}</b>'...", parse_mode=ParseMode.HTML)

    try:
        matched = await asyncio.to_thread(drive_service.default_drive_service.search_files, query)
        if not matched:
            await status_msg.edit_text(f"❌ No files found matching '<b>{html.escape(query)}</b>'.", parse_mode=ParseMode.HTML)
            return

        if len(matched) == 1:
            target_file = matched[0]
            await _deliver_file_to_chat(
                client,
                target_chat_id,
                status_msg,
                target_file,
                target_chat_name=target_chat_name,
            )
        else:
            state_manager.set_user_action(
                user_id,
                "getfile_select",
                {"target_chat_id": target_chat_id, "target_chat_name": target_chat_name},
            )

            buttons = []
            for f in matched[:6]:
                f_size = utils.format_file_size(int(f.get("size", 0)))
                label = utils.truncate_button_text(f"📄 {f['name']} ({f_size})", 32)
                buttons.append([InlineKeyboardButton(label, callback_data=f"grp_send:{f['id']}")])
            buttons.append([InlineKeyboardButton("❌ Cancel", callback_data="grp_cancel")])

            target_info = f" to <b>{html.escape(target_chat_name)}</b>" if target_chat_id != message.chat.id else ""
            await status_msg.edit_text(
                f"🔎 <b>Found {len(matched)} matching files.</b>\nSelect the file to deliver{target_info}:",
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode=ParseMode.HTML,
            )

    except Exception as exc:
        logger.exception("Failed to search files for getfile: %s", exc)
        await status_msg.edit_text(f"❌ Error searching Drive: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)


async def link_command(client: Client, message: Message) -> None:
    """Handle /link command to share direct Google Drive link."""
    if not await is_authorized_user(client, message):
        await message.reply_text("❌ Only group Admins or authorized users can request file links.")
        return

    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("💡 Usage: <code>/link &lt;filename or keyword&gt;</code>", parse_mode=ParseMode.HTML)
        return

    query = parts[1].strip()
    try:
        matched = await asyncio.to_thread(drive_service.default_drive_service.search_files, query)
        if not matched:
            await message.reply_text(f"❌ No files found matching '<b>{html.escape(query)}</b>'.", parse_mode=ParseMode.HTML)
            return

        lines = [f"🔗 <b>Google Drive Results for '{html.escape(query)}':</b>\n"]
        for f in matched[:5]:
            size_str = utils.format_file_size(int(f.get("size", 0)))
            link = f.get("webViewLink") or drive_service.default_drive_service.build_drive_link(f["id"])
            lines.append(f"• <a href='{link}'><b>{html.escape(f['name'])}</b></a> <i>({size_str})</i>")

        await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML, disable_web_page_preview=False)
    except Exception as exc:
        await message.reply_text(f"❌ Error: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)


async def upload_reply_command(client: Client, message: Message) -> None:
    """Handle /upload or /save in response to a media message in groups."""
    if not await is_authorized_user(client, message):
        await message.reply_text("❌ Only group Admins or authorized users can save files to Drive.")
        return

    if not message.reply_to_message:
        await message.reply_text("💡 Reply to any media message (document, video, audio) with <code>/upload</code> to save it to Drive.")
        return

    await media_handler(client, message.reply_to_message)


async def _deliver_file_to_chat(
    client: Client,
    chat_id: int | str,
    status_msg: Message,
    file_meta: dict[str, Any],
    target_chat_name: Optional[str] = None,
) -> None:
    """Download file from Google Drive and upload to Telegram chat (up to 2 GB)."""
    file_id = file_meta["id"]
    file_name = file_meta.get("name", "downloaded_file")
    file_size = int(file_meta.get("size", 0))
    mime_type = file_meta.get("mimeType", "")

    unique_id = uuid.uuid4().hex[:8]
    safe_name = utils.sanitize_filename(file_name)
    local_dest = config.DOWNLOADS_DIR / f"{unique_id}_{safe_name}"

    is_external = (chat_id != status_msg.chat.id)
    target_label = target_chat_name or str(chat_id)

    dl_tracker = utils.ProgressTracker(
        action_name="📥 Downloading from Drive",
        filename=safe_name,
        total_bytes=file_size,
        update_interval=3.5,
    )

    loop = asyncio.get_running_loop()

    def dl_progress(current: int, total: int) -> None:
        if dl_tracker.should_update():
            card = dl_tracker.format_status(current)

            async def _update() -> None:
                try:
                    await status_msg.edit_text(card, parse_mode=ParseMode.HTML)
                except MessageNotModified:
                    pass
                except Exception:
                    pass

            asyncio.run_coroutine_threadsafe(_update(), loop)

    try:
        dest_display = f" to <b>{html.escape(target_label)}</b>" if is_external else ""
        await status_msg.edit_text(
            f"⏳ <b>Downloading from Google Drive:</b> <code>{html.escape(safe_name)}</code>{dest_display}\n"
            f"📦 Size: {utils.format_file_size(file_size)}",
            parse_mode=ParseMode.HTML,
        )

        downloaded_path = await asyncio.to_thread(
            drive_service.default_drive_service.download_file,
            file_id=file_id,
            destination_path=local_dest,
            progress_callback=dl_progress,
        )

        await status_msg.edit_text(
            f"🚀 <b>Posting to Telegram:</b> <code>{html.escape(safe_name)}</code>{dest_display}\n"
            f"📦 Size: {utils.format_file_size(file_size)}",
            parse_mode=ParseMode.HTML,
        )

        caption = f"📄 <b>{html.escape(safe_name)}</b>\n📦 {utils.format_file_size(file_size)}"

        if "video" in mime_type:
            await client.send_video(chat_id, video=str(downloaded_path), caption=caption, parse_mode=ParseMode.HTML)
        elif "audio" in mime_type:
            await client.send_audio(chat_id, audio=str(downloaded_path), caption=caption, parse_mode=ParseMode.HTML)
        else:
            await client.send_document(chat_id, document=str(downloaded_path), caption=caption, parse_mode=ParseMode.HTML)

        if is_external:
            await status_msg.edit_text(
                f"✅ <b>File Delivered:</b> <code>{html.escape(safe_name)}</code>\n"
                f"📍 Destination: <b>{html.escape(target_label)}</b>",
                parse_mode=ParseMode.HTML,
            )
        else:
            await status_msg.edit_text(f"✅ <b>File Delivered:</b> <code>{html.escape(safe_name)}</code>", parse_mode=ParseMode.HTML)

    except Exception as exc:
        logger.exception("Failed to deliver file %s: %s", file_name, exc)
        await status_msg.edit_text(f"❌ Failed to deliver file: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
    finally:
        if local_dest.exists():
            local_dest.unlink(missing_ok=True)


def _build_url_confirmation_card(task_id: str, task: Dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    """Build the URL download confirmation card and inline keyboard with rename support."""
    size_bytes = task.get("size_bytes", 0)
    size_text = utils.format_file_size(size_bytes) if size_bytes > 0 else "Dynamic / Stream"
    provider_disp = task.get("provider") or "Direct HTTP"
    filename = task.get("filename", "download")
    target_name = task.get("target_name", "Root")
    host = task.get("host", "Unknown")

    buttons = [
        [InlineKeyboardButton("📥 Download & Upload to Drive", callback_data=f"act:url_dl:{task_id}")],
        [
            InlineKeyboardButton("✏️ Rename File", callback_data=f"act:url_rename:{task_id}"),
            InlineKeyboardButton("📂 Choose Drive Folder", callback_data="nav:select_mode:root"),
        ],
        [
            InlineKeyboardButton("🔎 Check Link", callback_data=f"act:url_check:{task_id}"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"act:url_cancel:{task_id}"),
        ],
    ]

    card = (
        "🔗 <b>Link received</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📄 <b>Title/File:</b> <code>{html.escape(filename)}</code>\n"
        f"📦 <b>Size:</b> {size_text}\n"
        f"🌐 <b>Source:</b> <code>{html.escape(host)}</code>\n"
        f"📁 <b>Target Folder:</b> <code>{html.escape(target_name)}</code>\n"
        f"⚡ <b>Provider:</b> {html.escape(provider_disp)}\n"
        f"📊 <b>Status:</b> Ready for Download\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💡 <i>Press Download to start, or Rename File to update the file name before uploading.</i>"
    )
    return card, InlineKeyboardMarkup(buttons)


async def _safe_edit_message(
    msg: Message,
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
    disable_web_page_preview: bool = True,
) -> None:
    """Edit a Telegram message while gracefully handling FloodWait and MessageNotModified."""
    try:
        await msg.edit_text(
            text,
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=disable_web_page_preview,
        )
    except FloodWait as fw:
        await asyncio.sleep(fw.value)
        try:
            await msg.edit_text(
                text,
                reply_markup=reply_markup,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=disable_web_page_preview,
            )
        except Exception:
            pass
    except MessageNotModified:
        pass
    except Exception as exc:
        logger.debug("Message edit error: %s", exc)


def _build_batch_prompt_text() -> str:
    """Return instructional prompt for /batch and /grouplink."""
    return (
        "📦 <b>Batch Upload from .txt File or Multiple Links</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "Send any of the following:\n"
        "• Attach a <code>.txt</code> file containing links (one or more per line)\n"
        "• Paste multiple <code>http://</code> / <code>https://</code> links in one message\n"
        "• Or reply <code>/batch</code> (or <code>/grouplink</code>) to an existing <code>.txt</code> file or link list\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💡 <i>All available files will be downloaded & uploaded sequentially to your selected Drive folder. "
        "Send /cancel to abort.</i>"
    )


def _build_batch_confirmation_card(batch_id: str, batch_task: Dict[str, Any]) -> tuple[str, InlineKeyboardMarkup]:
    """Build the confirmation card and inline keyboard for a batch link upload."""
    urls: List[str] = batch_task.get("urls", [])
    total = len(urls)
    source_label = batch_task.get("source_label", "Link List")
    target_name = batch_task.get("target_name", "Root")

    preview_lines = []
    for idx, url in enumerate(urls[:5], start=1):
        hint = utils.truncate_button_text(url_service.extract_filename_hint(url), 42)
        preview_lines.append(f"  {idx}. <code>{html.escape(hint)}</code>")
    if total > 5:
        preview_lines.append(f"  <i>...and {total - 5} more file(s)</i>")
    preview_block = "\n".join(preview_lines)

    buttons = [
        [InlineKeyboardButton(f"📥 Upload All ({total} links) to Drive", callback_data=f"act:batch_dl:{batch_id}")],
        [
            InlineKeyboardButton("📂 Choose Drive Folder", callback_data="nav:select_mode:root"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"act:batch_cancel:{batch_id}"),
        ],
    ]

    card = (
        "📦 <b>Batch Link List Ready</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📄 <b>Source:</b> <code>{html.escape(source_label)}</code>\n"
        f"🔗 <b>Links Detected:</b> <b>{total}</b>\n"
        f"📁 <b>Target Folder:</b> <code>{html.escape(target_name)}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"<b>Preview:</b>\n{preview_block}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "💡 <i>Files will download & upload one-by-one. Unavailable/expired links will be skipped automatically.</i>"
    )
    return card, InlineKeyboardMarkup(buttons)


# ---------------- CALLBACK QUERY HANDLER ---------------- #

async def callback_handler(client: Client, callback: CallbackQuery) -> None:
    """Route interactive inline keyboard callbacks."""
    data = callback.data
    user_id = callback.from_user.id

    if data == "noop":
        await callback.answer()
        return

    if data == "grp_cancel":
        await callback.message.delete()
        await callback.answer("Cancelled.")
        return

    if data.startswith("grp_send:"):
        file_id = data.split(":", 1)[1]
        await callback.answer("Fetching file from Drive...")
        target_chat_id = callback.message.chat.id
        target_chat_name = callback.message.chat.title or "this chat"
        user_action = state_manager.get_user_action(user_id)
        if user_action and user_action.get("action") == "getfile_select":
            target_data = user_action.get("data", {})
            target_chat_id = target_data.get("target_chat_id", target_chat_id)
            target_chat_name = target_data.get("target_chat_name", target_chat_name)
            state_manager.clear_user_action(user_id)
        try:
            meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, file_id)
            await _deliver_file_to_chat(
                client,
                target_chat_id,
                callback.message,
                meta,
                target_chat_name=target_chat_name,
            )
        except Exception as exc:
            await callback.message.edit_text(f"❌ Failed: {exc}")
        return

    # Delete confirmations
    if data.startswith("del:ask:"):
        if user_id not in config.ALLOWED_USER_IDS:
            await callback.answer("❌ Not authorized to delete files.", show_alert=True)
            return

        item_id = data.split(":", 2)[2]
        if item_id == config.DRIVE_FOLDER_ID:
            await callback.answer("❌ The root folder cannot be deleted.", show_alert=True)
            return

        is_valid = await asyncio.to_thread(
            drive_service.default_drive_service.is_within_managed_root, item_id
        )
        if not is_valid:
            await callback.answer("❌ Cannot delete items outside managed directory.", show_alert=True)
            return

        try:
            meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, item_id)
            name = meta.get("name", "Untitled")
            is_folder = meta.get("mimeType") == "application/vnd.google-apps.folder"
            size_str = utils.format_file_size(int(meta.get("size", 0))) if not is_folder else "Folder"
            parents = meta.get("parents", [])
            parent_id = parents[0] if parents else config.DRIVE_FOLDER_ID

            buttons = [
                [
                    InlineKeyboardButton("🗑 Yes, Move to Trash", callback_data=f"del:yes:{item_id}"),
                    InlineKeyboardButton("❌ Cancel", callback_data=f"del:no:{parent_id}"),
                ]
            ]

            confirm_text = (
                "⚠️ <b>Confirm Deletion</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"{'📁' if is_folder else '📄'} <b>Name:</b> <code>{html.escape(name)}</code>\n"
                f"📦 <b>Type/Size:</b> {size_str}\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "<i>This item will be safely moved to Google Drive Trash.\n"
                "It will NOT be permanently deleted immediately.</i>"
            )
            await callback.message.edit_text(confirm_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
            await callback.answer()
        except Exception as exc:
            logger.exception("Failed to prompt delete: %s", exc)
            await callback.answer(f"❌ Error: {exc}", show_alert=True)
        return

    if data.startswith("del:yes:"):
        if user_id not in config.ALLOWED_USER_IDS:
            await callback.answer("❌ Not authorized.", show_alert=True)
            return

        parts = data.split(":")
        item_id = parts[2]
        parent_id = parts[3] if len(parts) > 3 else None
        if item_id == config.DRIVE_FOLDER_ID:
            await callback.answer("❌ The root folder cannot be deleted.", show_alert=True)
            return

        await callback.answer("Moving to Trash...")
        try:
            meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, item_id)
            name = meta.get("name", "Item")
            if not parent_id:
                parents = meta.get("parents", [])
                parent_id = parents[0] if parents else config.DRIVE_FOLDER_ID

            await asyncio.to_thread(drive_service.default_drive_service.trash_file, item_id)

            buttons = [
                [InlineKeyboardButton("📁 Back to Folder", callback_data=f"nav:{parent_id}")],
                [InlineKeyboardButton("🏠 Main Menu", callback_data="menu:main")],
            ]
            success_text = (
                "✅ <b>Successfully Moved to Trash</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"<code>{html.escape(name)}</code> has been moved to Google Drive Trash.\n"
                "━━━━━━━━━━━━━━━━━━━━"
            )
            await callback.message.edit_text(success_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
        except Exception as exc:
            logger.exception("Failed to trash file %s: %s", item_id, exc)
            await callback.message.edit_text(f"❌ <b>Error deleting item:</b> {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
        return

    if data.startswith("del:no:"):
        parent_id = data.split(":", 2)[2]
        await callback.answer("Deletion cancelled.")
        try:
            folders, files = await asyncio.to_thread(drive_service.default_drive_service.list_children, parent_id)
            meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, parent_id)
            parents = meta.get("parents", [])
            up_parent = parents[0] if parents and parent_id != config.DRIVE_FOLDER_ID else None

            text, markup = build_folder_browser_keyboard(
                folder_id=parent_id,
                parent_id=up_parent,
                folders=folders,
                files=files,
                page=0,
                is_select_mode=False,
                folder_name=meta.get("name", "Root") if parent_id != config.DRIVE_FOLDER_ID else "Root",
            )
            await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception:
            text, keyboard = build_main_menu(user_id, callback.from_user.first_name)
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        return

    # Private menu callbacks require whitelist
    if user_id not in config.ALLOWED_USER_IDS:
        await callback.answer("❌ Not authorized.", show_alert=True)
        return

    # Clear pending text input prompt when user navigates via inline buttons
    pending = state_manager.get_user_action(user_id)
    if pending and pending.get("action") in ("awaiting_folder_name", "awaiting_search_query", "awaiting_url"):
        state_manager.clear_user_action(user_id)

    if data == "menu:main":
        text, keyboard = build_main_menu(user_id, callback.from_user.first_name)
        await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        await callback.answer()
        return

    if data == "act:folder_options":
        text, markup = build_folder_options_view(user_id)
        await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        await callback.answer()
        return

    if data == "act:delete_menu":
        await callback.answer()
        target_id, target_name = state_manager.get_upload_folder(user_id)
        try:
            folders, files = await asyncio.to_thread(drive_service.default_drive_service.list_children, target_id)
            text, markup = build_folder_browser_keyboard(
                folder_id=target_id,
                parent_id=None,
                folders=folders,
                files=files,
                page=0,
                is_select_mode=False,
            )
            await callback.message.edit_text(
                f"🗑 <b>Select any item to delete by clicking the 🗑 button:</b>\n\n{text}",
                reply_markup=markup,
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.exception("Failed to load delete browser: %s", exc)
            await callback.message.edit_text(f"❌ Error: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
        return

    if data == "act:group_info":
        info_text = (
            "👥 <b>Group Sharing Guide</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "You can add this bot to your private groups!\n\n"
            "<b>Available Group Features:</b>\n"
            "• <code>/getfile &lt;name&gt;</code> — Downloads file from Drive and posts it into the group (up to 2 GB).\n"
            "• <code>/link &lt;name&gt;</code> — Posts direct Google Drive view link into group.\n"
            "• Reply to any media with <code>/upload</code> — Saves file to Drive.\n\n"
            "🔒 <i>Only Group Admins or Owner can use these commands.</i>\n"
            "━━━━━━━━━━━━━━━━━━━━"
        )
        await callback.message.edit_text(
            info_text,
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back to Menu", callback_data="menu:main")]]),
            parse_mode=ParseMode.HTML,
        )
        await callback.answer()
        return

    if data == "act:status":
        await callback.answer("Checking status...")
        try:
            root_meta = await asyncio.to_thread(drive_service.default_drive_service.get_root_folder)
            root_name = root_meta.get("name", "Unknown")
            target_id, target_name = state_manager.get_upload_folder(user_id)
            dl_size = sum(f.stat().st_size for f in config.DOWNLOADS_DIR.glob("**/*") if f.is_file())

            text = (
                "📊 <b>System & Service Status</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "🟢 <b>MTProto Protocol:</b> Connected (2 GB Support Active)\n"
                f"🟢 <b>Google Drive API:</b> Connected\n"
                f"📁 <b>Drive Root Folder:</b> <code>{html.escape(root_name)}</code>\n"
                f"📌 <b>Active Upload Destination:</b> <code>{html.escape(target_name)}</code>\n"
                f"💾 <b>Local Cache Usage:</b> {utils.format_file_size(dl_size)}\n"
                "━━━━━━━━━━━━━━━━━━━━"
            )
            buttons = [[InlineKeyboardButton("⬅️ Back to Menu", callback_data="menu:main")]]
            await callback.message.edit_text(text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
        except Exception as exc:
            logger.exception("Status check failed: %s", exc)
            await callback.message.edit_text(f"❌ <b>Error:</b> {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
        return

    if data == "act:help":
        await callback.answer()
        help_text = (
            "📖 <b>Google Drive 2 GB Bot — Command Guide</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "<b>Direct Large File Transfers (up to 2,000 MB):</b>\n"
            "• Forward or upload any Document, Video, or Audio.\n"
            "• Real-time progress updates with speed and ETA.\n"
            "• Auto cleanup immediately after Drive confirmation.\n\n"
            "<b>Private Chat Commands:</b>\n"
            "• /start — Open main dashboard menu\n"
            "• /list or /browse — Explore Drive folders & files\n"
            "• /folders or /folder — View folder hierarchy & structure\n"
            "• /setfolder &lt;name&gt; — Pick destination folder for your uploads\n"
            "• /mkdir &lt;folder_name&gt; — Create a new folder\n"
            "• /search &lt;keyword&gt; — Search files inside Drive\n"
            "• /delete &lt;keyword&gt; — Select files or folders to move to Trash\n"
            "• /status — Check bot health, MTProto and Drive status\n"
            "• /cancel — Cancel any active interactive prompt\n\n"
            "<b>Group Commands (for Admins / Owner):</b>\n"
            "• /getfile &lt;keyword&gt; — Fetch file from Drive and post directly into the group\n"
            "• /link &lt;keyword&gt; — Post direct Google Drive link into group\n"
            "• Reply with /upload or /save — Save any group file into Drive\n"
            "━━━━━━━━━━━━━━━━━━━━"
        )
        buttons = [[InlineKeyboardButton("⬅️ Back to Menu", callback_data="menu:main")]]
        await callback.message.edit_text(help_text, reply_markup=InlineKeyboardMarkup(buttons), parse_mode=ParseMode.HTML)
        return

    if data == "act:folders":
        await callback.answer("Loading folder hierarchy...")
        target_id, target_name = state_manager.get_upload_folder(user_id)
        try:
            tree = await asyncio.to_thread(drive_service.default_drive_service.get_folder_tree)
            lines = [
                "🗂️ <b>Google Drive Folder Hierarchy</b>",
                "━━━━━━━━━━━━━━━━━━━━",
            ]
            buttons = []
            folder_btn_row = []

            for item in tree:
                name = item["name"]
                depth = item["depth"]
                item_id = item["id"]
                if depth == 0:
                    is_current = item_id == target_id
                    marker = " 👈 <i>(Active)</i>" if is_current else ""
                    lines.append(f"📁 <b>{html.escape(name)}</b> <i>(Root)</i>{marker}")
                else:
                    indent = "   " * (depth - 1)
                    is_current = item_id == target_id
                    marker = " 👈 <b>(Active)</b>" if is_current else ""
                    lines.append(f"{indent}└── 📁 <code>{html.escape(name)}</code>{marker}")

                    btn_label = utils.truncate_button_text(f"📁 {name}", 20)
                    folder_btn_row.append(InlineKeyboardButton(btn_label, callback_data=f"nav:{item_id}"))
                    if len(folder_btn_row) == 2:
                        buttons.append(folder_btn_row)
                        folder_btn_row = []

            if folder_btn_row:
                buttons.append(folder_btn_row)

            lines.append("━━━━━━━━━━━━━━━━━━━━")
            lines.append(f"📌 <b>Active Upload Target:</b> <code>{html.escape(target_name)}</code>")
            lines.append("💡 <i>Click any folder button to explore or change target:</i>")

            if target_id != config.DRIVE_FOLDER_ID:
                try:
                    parent_info = await asyncio.to_thread(drive_service.default_drive_service.get_parent_folder, target_id)
                    if parent_info:
                        p_name = parent_info.get("name", "Parent")
                        p_id = parent_info.get("id")
                        buttons.append([
                            InlineKeyboardButton(f"🔙 Set Parent Target ({p_name})", callback_data=f"sel:{p_id}")
                        ])
                except Exception as p_err:
                    logger.debug("Could not resolve parent for hierarchy back button: %s", p_err)

            buttons.append([
                InlineKeyboardButton("📂 Set Target Folder", callback_data="nav:select_mode:root"),
                InlineKeyboardButton("➕ New Folder", callback_data="act:mkdir"),
            ])
            buttons.append([
                InlineKeyboardButton("📁 Folder Options", callback_data="act:folder_options"),
                InlineKeyboardButton("🏠 Main Menu", callback_data="menu:main"),
            ])

            await callback.message.edit_text(
                "\n".join(lines),
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            logger.exception("Failed to load folder hierarchy: %s", exc)
            await callback.message.edit_text(f"❌ <b>Error:</b> {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
        return

    if data == "act:mkdir" or data.startswith("act:mkdir:"):
        parts = data.split(":")
        explicit_parent_id = parts[2] if len(parts) > 2 and parts[2] else None
        from_select_mode = len(parts) > 3 and parts[3] == "1"

        if explicit_parent_id:
            parent_id = config.DRIVE_FOLDER_ID if explicit_parent_id == "root" else explicit_parent_id
            if parent_id == config.DRIVE_FOLDER_ID:
                parent_name = "Root"
            else:
                try:
                    is_valid = await asyncio.to_thread(
                        drive_service.default_drive_service.is_within_managed_root, parent_id
                    )
                    if not is_valid:
                        await callback.answer("❌ Folder is outside managed root.", show_alert=True)
                        return
                    meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, parent_id)
                    parent_name = meta.get("name", "Selected Folder")
                except Exception as exc:
                    await callback.answer(f"❌ Error: {str(exc)[:150]}", show_alert=True)
                    return
        else:
            parent_id, parent_name = state_manager.get_upload_folder(user_id)

        state_manager.set_user_action(
            user_id,
            "awaiting_folder_name",
            {"parent_id": parent_id, "parent_name": parent_name, "from_select_mode": from_select_mode},
        )
        text, markup = _build_mkdir_prompt(parent_id, parent_name, from_select_mode=from_select_mode)
        await callback.message.reply_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        await callback.answer()
        return

    if data == "act:search":
        state_manager.set_user_action(user_id, "awaiting_search_query")
        await callback.message.reply_text("🔎 Please type the filename or keyword to search for, or /cancel to abort:")
        await callback.answer()
        return

    if data.startswith("sel:"):
        selected_folder_id = data.split(":", 1)[1]
        try:
            meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, selected_folder_id)
            folder_name = meta.get("name", "Unknown Folder")
            state_manager.set_upload_folder(user_id, selected_folder_id, folder_name)
            await callback.answer(f"✅ Target folder set to: {folder_name}", show_alert=True)
            text, keyboard = build_main_menu(user_id, callback.from_user.first_name)
            await callback.message.edit_text(text, reply_markup=keyboard, parse_mode=ParseMode.HTML)
        except Exception as exc:
            await callback.answer(f"❌ Failed to set folder: {exc}", show_alert=True)
        return

    if data.startswith("nav:") or data.startswith("refresh:"):
        parts = data.split(":")
        is_select_mode = False
        target_folder_id = config.DRIVE_FOLDER_ID

        if parts[0] == "refresh":
            target_folder_id = parts[1]
            is_select_mode = len(parts) > 2 and parts[2] == "1"
        elif parts[1] == "root":
            target_folder_id = config.DRIVE_FOLDER_ID
        elif parts[1] == "select_mode":
            target_folder_id = parts[2] if len(parts) > 2 and parts[2] != "root" else config.DRIVE_FOLDER_ID
            is_select_mode = True
        elif parts[1] == "sel_mode":
            target_folder_id = parts[2]
            is_select_mode = True
        else:
            target_folder_id = parts[1]

        await callback.answer("Loading...")
        try:
            folders, files = await asyncio.to_thread(drive_service.default_drive_service.list_children, target_folder_id)
            meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, target_folder_id)
            parent_id = meta.get("parents", [None])[0] if target_folder_id != config.DRIVE_FOLDER_ID else None
            parent_name = None
            if parent_id and parent_id != target_folder_id:
                try:
                    p_meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, parent_id)
                    parent_name = p_meta.get("name", "Parent")
                except Exception:
                    parent_name = "Parent"

            text, markup = build_folder_browser_keyboard(
                folder_id=target_folder_id,
                parent_id=parent_id,
                folders=folders,
                files=files,
                page=0,
                is_select_mode=is_select_mode,
                folder_name=meta.get("name", "Root") if target_folder_id != config.DRIVE_FOLDER_ID else "Root",
                parent_name=parent_name,
            )
            await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as exc:
            logger.exception("Error navigating folder %s: %s", target_folder_id, exc)
            await callback.answer(f"❌ Error: {exc}", show_alert=True)
        return

    if data.startswith("page:"):
        _, folder_id, page_str, sel_str = data.split(":")
        page = int(page_str)
        is_select_mode = sel_str == "1"
        try:
            folders, files = await asyncio.to_thread(drive_service.default_drive_service.list_children, folder_id)
            meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, folder_id)
            parent_id = meta.get("parents", [None])[0] if folder_id != config.DRIVE_FOLDER_ID else None
            parent_name = None
            if parent_id and parent_id != folder_id:
                try:
                    p_meta = await asyncio.to_thread(drive_service.default_drive_service.get_metadata, parent_id)
                    parent_name = p_meta.get("name", "Parent")
                except Exception:
                    parent_name = "Parent"

            text, markup = build_folder_browser_keyboard(
                folder_id=folder_id,
                parent_id=parent_id,
                folders=folders,
                files=files,
                page=page,
                is_select_mode=is_select_mode,
                folder_name=meta.get("name", "Root") if folder_id != config.DRIVE_FOLDER_ID else "Root",
                parent_name=parent_name,
            )
            await callback.message.edit_text(text, reply_markup=markup, parse_mode=ParseMode.HTML)
            await callback.answer()
        except Exception as exc:
            await callback.answer(f"❌ Error: {exc}", show_alert=True)
        return

    # URL Downloader Prompt from Main Menu
    if data == "act:url_prompt":
        state_manager.set_user_action(user_id, {"action": "awaiting_url"})
        await callback.answer()
        await callback.message.reply_text(
            "🔗 <b>Download from Public URL:</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Please paste or send the direct download link into this chat.\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 <i>Tip: Send /cancel at any time to cancel.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    # Batch Downloader Prompt from Main Menu
    if data == "act:batch_prompt":
        state_manager.set_user_action(user_id, {"action": "awaiting_batch_links"})
        await callback.answer()
        await callback.message.reply_text(_build_batch_prompt_text(), parse_mode=ParseMode.HTML)
        return

    # Batch Downloader Cancel (before starting)
    if data.startswith("act:batch_cancel:"):
        batch_id = data.split(":", 2)[2]
        url_service.pop_pending_task(batch_id)
        await _safe_edit_message(callback.message, "❌ <b>Batch transfer canceled.</b>")
        await callback.answer("Canceled.")
        return

    # Batch Downloader Stop (while running)
    if data.startswith("act:batch_stop:"):
        batch_id = data.split(":", 2)[2]
        _STOPPED_BATCHES.add(batch_id)
        await callback.answer("Stopping batch after current file completes...", show_alert=False)
        return

    # Batch Downloader Execute
    if data.startswith("act:batch_dl:"):
        batch_id = data.split(":", 2)[2]
        batch_task = url_service.pop_pending_task(batch_id)
        if not batch_task or batch_task.get("type") != "batch":
            await callback.answer("❌ This batch request has expired. Please re-send your .txt file or links.", show_alert=True)
            return

        await callback.answer("Starting batch transfer...")
        await _run_batch_job(client, callback, batch_id, batch_task)
        return

    # URL Downloader Cancel
    if data.startswith("act:url_cancel:"):
        task_id = data.split(":", 2)[2]
        url_service.pop_pending_task(task_id)
        await callback.message.edit_text("❌ <b>Link transfer canceled.</b>", parse_mode=ParseMode.HTML)
        await callback.answer("Canceled.")
        return

    # URL Downloader Rename File (update file name before download & upload)
    if data.startswith("act:url_rename:"):
        task_id = data.split(":", 2)[2]
        task = url_service.get_pending_task(task_id)
        if not task:
            await callback.answer("❌ This link request has expired. Please re-send the link.", show_alert=True)
            return

        current_name = task.get("filename", "")
        state_manager.set_user_action(
            user_id,
            "awaiting_url_rename",
            {
                "task_id": task_id,
                "message_id": callback.message.id,
                "chat_id": callback.message.chat.id,
                "old_filename": current_name,
            },
        )
        await callback.answer()
        await callback.message.reply_text(
            "✏️ <b>Rename File:</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📄 <b>Current Name:</b> <code>{html.escape(current_name)}</code>\n\n"
            "Please send the new file name in your next message.\n"
            "<i>(You can include or omit the extension; the original extension is retained if omitted)</i>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 <i>Send /cancel to keep the current name.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    # URL Downloader Check Link
    if data.startswith("act:url_check:"):
        task_id = data.split(":", 2)[2]
        task = url_service.get_pending_task(task_id)
        if not task:
            await callback.answer("❌ This link request has expired. Please re-send the link.", show_alert=True)
            return
        await callback.answer("🔎 Checking link availability...")
        try:
            meta = await asyncio.to_thread(url_service.probe_url, task["url"])
            if not task.get("custom_filename"):
                task["filename"] = meta["filename"]
            task.update({
                "size_bytes": meta["size_bytes"],
                "mime_type": meta["mime_type"],
                "provider": meta.get("provider_name") or meta.get("provider"),
            })
            url_service.store_pending_task(task_id, task)
            card, markup = _build_url_confirmation_card(task_id, task)
            try:
                await callback.message.edit_text(card, reply_markup=markup, parse_mode=ParseMode.HTML)
            except Exception:
                pass
            size_disp = utils.format_file_size(meta["size_bytes"]) if meta["size_bytes"] > 0 else "Dynamic Stream"
            await callback.answer(f"✅ Verified: {task['filename']}\nSize: {size_disp}", show_alert=True)
        except Exception as exc:
            await callback.answer(f"⚠️ Error checking link: {exc}", show_alert=True)
        return

    # URL Downloader Execute
    if data.startswith("act:url_dl:"):
        task_id = data.split(":", 2)[2]
        task = url_service.pop_pending_task(task_id)
        if not task:
            await callback.answer("❌ This link request has expired. Please re-send the link.", show_alert=True)
            return

        await callback.answer("Starting URL transfer...")
        safe_name = utils.sanitize_filename(task["filename"])
        file_size = task.get("size_bytes", 0)
        # Use user's latest selected destination folder
        current_target_id, current_target_name = state_manager.get_upload_folder(callback.from_user.id)
        target_id = current_target_id or task.get("target_id") or config.DRIVE_FOLDER_ID
        target_name = current_target_name or task.get("target_name", "Root")
        url = task["url"]
        mime_type = task.get("mime_type")

        global _QUEUE_COUNT
        is_queued = TRANSFER_SEMAPHORE.locked()
        if is_queued:
            _QUEUE_COUNT += 1
            pos = _QUEUE_COUNT
            active_info = ""
            if _ACTIVE_TRANSFER.get("filename"):
                active_info = (
                    f"⚡ <b>Active Transfer:</b> <code>{html.escape(_ACTIVE_TRANSFER.get('filename', ''))}</code>\n"
                    f"📊 <b>Active Progress:</b> {_ACTIVE_TRANSFER.get('status', 'in progress')}\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                )
            await callback.message.edit_text(
                "⏳ <b>Transfer Queued</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"📄 <b>File:</b> <code>{html.escape(safe_name)}</code>\n"
                f"📦 <b>Size:</b> {utils.format_file_size(file_size)}\n"
                f"📁 <b>Target:</b> <code>{html.escape(target_name)}</code>\n"
                f"🔄 <b>Queue Position:</b> #{pos}\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"{active_info}"
                "💡 <i>Will start automatically when active transfer completes.</i>",
                parse_mode=ParseMode.HTML,
            )

        unique_id = uuid.uuid4().hex[:8]
        local_dest = config.DOWNLOADS_DIR / f"{unique_id}_{safe_name}"

        async with TRANSFER_SEMAPHORE:
            if is_queued:
                _QUEUE_COUNT = max(0, _QUEUE_COUNT - 1)
                try:
                    await callback.message.edit_text(
                        "⚡ <b>Starting Transfer...</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"📄 <b>File:</b> <code>{html.escape(safe_name)}</code>\n"
                        f"📦 <b>Size:</b> {utils.format_file_size(file_size)}\n"
                        f"📁 <b>Target:</b> <code>{html.escape(target_name)}</code>\n"
                        "━━━━━━━━━━━━━━━━━━━━",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass

            start_time = time.time()
            _ACTIVE_TRANSFER["filename"] = safe_name
            _ACTIVE_TRANSFER["status"] = "Starting..."

            dl_tracker = utils.ProgressTracker(
                action_name="📥 Downloading from URL",
                filename=safe_name,
                total_bytes=file_size,
                target_folder=target_name,
                update_interval=3.5,
            )

            loop = asyncio.get_running_loop()

            def dl_progress(current: int, total: int) -> None:
                pct = (current / total * 100) if total > 0 else 0
                _ACTIVE_TRANSFER["status"] = f"{pct:.1f}% ({utils.format_file_size(current)}/{utils.format_file_size(total)})"
                if dl_tracker.should_update():
                    card = dl_tracker.format_status(current)

                    async def _update() -> None:
                        try:
                            await callback.message.edit_text(card, parse_mode=ParseMode.HTML)
                        except FloodWait as fw:
                            await asyncio.sleep(fw.value)
                            try:
                                await callback.message.edit_text(card, parse_mode=ParseMode.HTML)
                            except Exception:
                                pass
                        except MessageNotModified:
                            pass
                        except Exception as e:
                            logger.debug("URL download progress edit error: %s", e)

                    asyncio.run_coroutine_threadsafe(_update(), loop)

            def on_status_change(status_text: str) -> None:
                async def _send_status() -> None:
                    try:
                        await callback.message.edit_text(
                            "⚡ <b>Transfer in Progress</b>\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            f"📄 <b>File:</b> <code>{html.escape(safe_name)}</code>\n"
                            f"{status_text}\n"
                            "━━━━━━━━━━━━━━━━━━━━",
                            parse_mode=ParseMode.HTML,
                        )
                    except Exception:
                        pass
                asyncio.run_coroutine_threadsafe(_send_status(), loop)

            try:
                # Step 1: Stream download from remote URL with auto-resuming Range support
                logger.info("Starting URL streaming download for '%s' from %s", safe_name, url)
                dest_path, actual_size, detected_mime = await asyncio.to_thread(
                    url_service.stream_url_to_file,
                    url=url,
                    destination_path=local_dest,
                    progress_callback=dl_progress,
                    status_callback=on_status_change,
                )

                # Step 2: Upload to Google Drive
                up_tracker = utils.ProgressTracker(
                    action_name="☁️ Uploading to Google Drive",
                    filename=safe_name,
                    total_bytes=actual_size,
                    target_folder=target_name,
                    update_interval=3.5,
                )

                def up_progress(current_bytes: int, total_bytes: int) -> None:
                    pct = (current_bytes / total_bytes * 100) if total_bytes > 0 else 0
                    _ACTIVE_TRANSFER["status"] = f"Drive upload {pct:.1f}%"
                    if up_tracker.should_update():
                        card = up_tracker.format_status(current_bytes)

                        async def _update_up() -> None:
                            try:
                                await callback.message.edit_text(card, parse_mode=ParseMode.HTML)
                            except FloodWait as fw:
                                await asyncio.sleep(fw.value)
                                try:
                                    await callback.message.edit_text(card, parse_mode=ParseMode.HTML)
                                except Exception:
                                    pass
                            except MessageNotModified:
                                pass
                            except Exception as e:
                                logger.debug("URL upload progress edit error: %s", e)

                        asyncio.run_coroutine_threadsafe(_update_up(), loop)

                uploaded = await asyncio.to_thread(
                    drive_service.default_drive_service.upload_file,
                    local_path=dest_path,
                    filename=safe_name,
                    mime_type=detected_mime or mime_type,
                    folder_id=target_id,
                    progress_callback=up_progress,
                )

                view_link = uploaded.get("webViewLink") or drive_service.default_drive_service.build_drive_link(uploaded["id"])
                elapsed = time.time() - start_time

                completion_card = utils.format_completion_card(
                    filename=uploaded.get("name", safe_name),
                    file_size=actual_size,
                    folder_name=target_name,
                    elapsed_seconds=elapsed,
                    view_link=view_link,
                )

                try:
                    await callback.message.edit_text(completion_card, parse_mode=ParseMode.HTML, disable_web_page_preview=False)
                except FloodWait as fw:
                    await asyncio.sleep(fw.value)
                    await callback.message.edit_text(completion_card, parse_mode=ParseMode.HTML, disable_web_page_preview=False)

                # Send explicit chat notification text message
                try:
                    await client.send_message(
                        chat_id=callback.message.chat.id,
                        text=(
                            "🎉 <b>Transfer Complete Notification</b>\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            f"📄 <b>File:</b> <code>{html.escape(uploaded.get('name', safe_name))}</code>\n"
                            f"📦 <b>Size:</b> {utils.format_file_size(actual_size)}\n"
                            f"📁 <b>Target Folder:</b> <code>{html.escape(target_name)}</code>\n"
                            f"⏱️ <b>Time:</b> {utils.format_time(elapsed)}\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            f"🔗 <a href='{view_link}'>Open in Google Drive</a>"
                        ),
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=False,
                    )
                except Exception as notif_err:
                    logger.debug("Could not send completion chat notification: %s", notif_err)

                logger.info("Completed URL transfer for '%s' in %.1fs", safe_name, elapsed)

            except Exception as exc:
                logger.exception("URL transfer failed for '%s': %s", safe_name, exc)
                err_text = html.escape(str(exc))
                try:
                    await callback.message.edit_text(
                        f"❌ <b>Transfer Failed:</b>\n\n<code>{err_text}</code>",
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    pass

                # Send explicit chat error notification text message
                try:
                    await client.send_message(
                        chat_id=callback.message.chat.id,
                        text=(
                            "🚨 <b>Transfer Error Alert</b>\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            f"📄 <b>File:</b> <code>{html.escape(safe_name)}</code>\n"
                            f"⚠️ <b>Error:</b> <code>{err_text}</code>\n"
                            "━━━━━━━━━━━━━━━━━━━━\n"
                            "💡 <i>Please verify the link validity or server availability.</i>"
                        ),
                        parse_mode=ParseMode.HTML,
                    )
                except Exception as notif_err:
                    logger.debug("Could not send error chat notification: %s", notif_err)
            finally:
                _ACTIVE_TRANSFER.clear()
                try:
                    if local_dest.exists():
                        local_dest.unlink(missing_ok=True)
                    if "dest_path" in locals() and dest_path and Path(dest_path).exists():
                        Path(dest_path).unlink(missing_ok=True)
                    for leftover in config.DOWNLOADS_DIR.glob(f"{unique_id}_*"):
                        leftover.unlink(missing_ok=True)
                    logger.info("Cleaned up all temporary files for transfer '%s'", unique_id)
                except Exception as clean_err:
                    logger.debug("Error during temp cleanup for %s: %s", unique_id, clean_err)
        return

    await callback.answer()


# ---------------- TEXT PROMPT & URL HANDLER ---------------- #

async def handle_incoming_url(client: Client, message: Message, url: str, custom_filename: Optional[str] = None) -> None:
    """Inspect an incoming public URL and present the confirmation card."""
    wait_msg = await message.reply_text("🔍 <b>Inspecting link...</b>", parse_mode=ParseMode.HTML)
    try:
        meta = await asyncio.to_thread(url_service.probe_url, url)
        if meta["is_html"]:
            await wait_msg.edit_text(
                "⚠️ <b>Web Page Detected:</b>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                f"🌐 <b>Host:</b> <code>{html.escape(meta['host'])}</code>\n"
                f"📄 <b>Type:</b> <code>text/html</code>\n"
                "━━━━━━━━━━━━━━━━━━━━\n"
                "💡 <i>This link points to an HTML webpage or login page, not a direct downloadable file. Please provide a direct download link.</i>",
                parse_mode=ParseMode.HTML,
            )
            return

        final_filename = meta["filename"]
        has_custom = False
        if custom_filename:
            clean_custom = utils.sanitize_filename(custom_filename)
            old_ext = Path(meta["filename"]).suffix
            new_ext = Path(clean_custom).suffix
            if old_ext and not new_ext:
                clean_custom = f"{clean_custom}{old_ext}"
            final_filename = clean_custom
            has_custom = True

        target_id, target_name = state_manager.get_upload_folder(message.from_user.id)
        task_id = uuid.uuid4().hex[:8]
        task_data = {
            "url": meta["url"],
            "filename": final_filename,
            "original_filename": meta["filename"],
            "size_bytes": meta["size_bytes"],
            "mime_type": meta["mime_type"],
            "host": meta["host"],
            "provider": meta.get("provider_name") or meta.get("provider"),
            "target_id": target_id,
            "target_name": target_name,
            "user_id": message.from_user.id,
            "custom_filename": has_custom,
        }
        url_service.store_pending_task(task_id, task_data)

        card, markup = _build_url_confirmation_card(task_id, task_data)
        await wait_msg.edit_text(card, reply_markup=markup, parse_mode=ParseMode.HTML)

    except url_service.SSRFSecurityError as sec_err:
        logger.warning("SSRF blocked for user %s: %s", message.from_user.id, sec_err)
        await wait_msg.edit_text(f"🛑 <b>Security Error:</b>\n\n<code>{html.escape(str(sec_err))}</code>", parse_mode=ParseMode.HTML)
    except Exception as exc:
        logger.exception("Failed to probe URL '%s': %s", url, exc)
        await wait_msg.edit_text(f"❌ <b>Link Check Failed:</b>\n\n<code>{html.escape(str(exc))}</code>", parse_mode=ParseMode.HTML)


@restricted
async def url_command(client: Client, message: Message) -> None:
    """Handle /url, /download, /dl <link> [new_name] to download a file from a public URL to Google Drive."""
    parts = message.text.split(maxsplit=2)
    if len(parts) < 2 or not parts[1].strip():
        state_manager.set_user_action(message.from_user.id, "awaiting_url")
        await message.reply_text(
            "🔗 <b>Download from Public URL:</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "Please paste or send the direct download link into this chat.\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 <i>Tip: You can also use:</i> <code>/url &lt;link&gt; [optional_file_name]</code>\n"
            "<i>Send /cancel to abort.</i>",
            parse_mode=ParseMode.HTML,
        )
        return

    url = parts[1].strip()
    custom_filename = parts[2].strip() if len(parts) > 2 and parts[2].strip() else None
    await handle_incoming_url(client, message, url, custom_filename=custom_filename)


def _is_supported_batch_document(doc: Any) -> bool:
    """Return True if the Telegram document looks like a .txt / plain-text link list."""
    file_name = (getattr(doc, "file_name", None) or "").lower()
    mime_type = (getattr(doc, "mime_type", None) or "").lower()
    if file_name.endswith((".txt", ".urls", ".list", ".log", ".csv")):
        return True
    if mime_type.startswith("text/"):
        return True
    return False


async def _present_batch_confirmation(message: Message, urls: List[str], source_label: str) -> None:
    """Store a pending batch job and display the confirmation card."""
    user = message.from_user
    target_id, target_name = state_manager.get_upload_folder(user.id)
    batch_id = uuid.uuid4().hex[:8]
    batch_data: Dict[str, Any] = {
        "type": "batch",
        "urls": urls,
        "source_label": source_label,
        "target_id": target_id,
        "target_name": target_name,
        "user_id": user.id,
    }
    url_service.store_pending_task(batch_id, batch_data)
    card, markup = _build_batch_confirmation_card(batch_id, batch_data)
    await message.reply_text(card, reply_markup=markup, parse_mode=ParseMode.HTML, disable_web_page_preview=True)


async def handle_batch_document(
    client: Client,
    doc_message: Message,
    reply_target: Optional[Message] = None,
) -> None:
    """Parse URLs from an attached .txt document and present a batch upload confirmation card."""
    target_msg = reply_target or doc_message
    doc = doc_message.document
    if not doc or not _is_supported_batch_document(doc):
        await target_msg.reply_text(
            "❌ <b>Unsupported File Type:</b> Please attach a <code>.txt</code> file containing HTTP/HTTPS links.",
            parse_mode=ParseMode.HTML,
        )
        return

    file_size = getattr(doc, "file_size", 0) or 0
    if file_size > BATCH_MAX_TXT_BYTES:
        await target_msg.reply_text(
            f"❌ <b>Text File Too Large:</b> Maximum supported link-list size is {utils.format_file_size(BATCH_MAX_TXT_BYTES)}.",
            parse_mode=ParseMode.HTML,
        )
        return

    wait_msg = await target_msg.reply_text("📄 <b>Reading links from file...</b>", parse_mode=ParseMode.HTML)
    try:
        downloaded = await doc_message.download(in_memory=True)
        raw_bytes = bytes(downloaded.getbuffer())
        try:
            raw_text = raw_bytes.decode("utf-8-sig")
        except UnicodeDecodeError:
            raw_text = raw_bytes.decode("latin-1", errors="replace")

        urls = url_service.extract_urls_from_text(raw_text)
        if not urls:
            await _safe_edit_message(
                wait_msg,
                f"❌ <b>No valid HTTP/HTTPS links found</b> in <code>{html.escape(doc.file_name or 'file.txt')}</code>.",
            )
            return

        source_label = doc.file_name or "links.txt"
        user_id = target_msg.from_user.id
        target_id, target_name = state_manager.get_upload_folder(user_id)
        batch_id = uuid.uuid4().hex[:8]
        batch_data: Dict[str, Any] = {
            "type": "batch",
            "urls": urls,
            "source_label": source_label,
            "target_id": target_id,
            "target_name": target_name,
            "user_id": user_id,
        }
        url_service.store_pending_task(batch_id, batch_data)
        card, markup = _build_batch_confirmation_card(batch_id, batch_data)
        await _safe_edit_message(wait_msg, card, reply_markup=markup)
    except Exception as exc:
        logger.exception("Failed to parse batch document: %s", exc)
        await _safe_edit_message(wait_msg, f"❌ <b>Failed to read file:</b>\n\n<code>{html.escape(str(exc))}</code>")


async def handle_batch_text(client: Client, message: Message, raw_text: str) -> None:
    """Extract multiple URLs from a text message and present a batch upload confirmation card."""
    urls = url_service.extract_urls_from_text(raw_text)
    if not urls:
        await message.reply_text(
            "❌ No valid HTTP/HTTPS links detected. Send a <code>.txt</code> file, paste links, or send /cancel.",
            parse_mode=ParseMode.HTML,
        )
        return

    if len(urls) == 1:
        await handle_incoming_url(client, message, urls[0])
        return

    await _present_batch_confirmation(message, urls, source_label="Pasted Link List")


async def _send_chunked_html(client: Client, chat_id: int | str, lines: List[str], max_len: int = 3800) -> None:
    """Send a list of HTML lines split cleanly across multiple messages if exceeding Telegram's 4096-char limit."""
    chunk: List[str] = []
    chunk_len = 0
    for line in lines:
        line_len = len(line) + 1
        if chunk and chunk_len + line_len > max_len:
            await client.send_message(
                chat_id=chat_id,
                text="\n".join(chunk),
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            chunk = []
            chunk_len = 0
        chunk.append(line)
        chunk_len += line_len
    if chunk:
        await client.send_message(
            chat_id=chat_id,
            text="\n".join(chunk),
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


def _format_batch_status_header(
    idx: int,
    total: int,
    ok_count: int,
    fail_count: int,
    target_name: str,
    filename: str,
    phase_body: str,
) -> str:
    """Format the live batch transfer status card."""
    return (
        f"📦 <b>Batch Upload in Progress ({idx}/{total})</b>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"✅ <b>Uploaded:</b> {ok_count}  |  ❌ <b>Failed/Skipped:</b> {fail_count}\n"
        f"📁 <b>Target:</b> <code>{html.escape(target_name)}</code>\n"
        f"📄 <b>Current:</b> <code>{html.escape(filename)}</code>\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"{phase_body}"
    )


async def _transfer_one_batch_url(
    url: str,
    idx: int,
    total: int,
    ok_count: int,
    fail_count: int,
    target_id: str,
    target_name: str,
    status_msg: Message,
    stop_markup: InlineKeyboardMarkup,
) -> tuple[str, int, str]:
    """Probe, download, upload to Drive, and clean up a single URL in a batch job."""
    hint_name = utils.sanitize_filename(url_service.extract_filename_hint(url))
    await _safe_edit_message(
        status_msg,
        _format_batch_status_header(
            idx, total, ok_count, fail_count, target_name, hint_name, "🔍 <i>Inspecting link availability...</i>"
        ),
        reply_markup=stop_markup,
    )

    meta = await asyncio.to_thread(url_service.probe_url, url)
    if meta.get("is_html"):
        raise ValueError("Link points to an HTML webpage (not a direct downloadable file)")

    safe_name = utils.sanitize_filename(meta.get("filename") or hint_name)
    file_size = int(meta.get("size_bytes") or 0)
    mime_type = meta.get("mime_type")

    if file_size > config.MAX_URL_DOWNLOAD_BYTES:
        raise ValueError(
            f"File size ({utils.format_file_size(file_size)}) exceeds limit ({utils.format_file_size(config.MAX_URL_DOWNLOAD_BYTES)})"
        )

    if file_size > 0:
        is_ok, free_bytes, needed_bytes = utils.check_disk_space(file_size, config.DOWNLOADS_DIR)
        if not is_ok:
            raise RuntimeError(
                f"Insufficient disk space (free: {utils.format_file_size(free_bytes)}, needed: {utils.format_file_size(needed_bytes)})"
            )

    unique_id = uuid.uuid4().hex[:8]
    local_dest = config.DOWNLOADS_DIR / f"{unique_id}_{safe_name}"
    dest_path: Optional[Path] = None
    loop = asyncio.get_running_loop()

    _ACTIVE_TRANSFER["filename"] = safe_name
    _ACTIVE_TRANSFER["status"] = f"Batch {idx}/{total}: Starting..."

    dl_tracker = utils.ProgressTracker(
        action_name="📥 Downloading from URL",
        filename=safe_name,
        total_bytes=file_size,
        target_folder=target_name,
        update_interval=4.0,
    )

    def dl_progress(current: int, total_b: int) -> None:
        pct = (current / total_b * 100) if total_b > 0 else 0
        _ACTIVE_TRANSFER["status"] = f"Batch {idx}/{total}: {pct:.1f}%"
        if dl_tracker.should_update():
            body = dl_tracker.format_status(current)
            card = _format_batch_status_header(idx, total, ok_count, fail_count, target_name, safe_name, body)
            asyncio.run_coroutine_threadsafe(_safe_edit_message(status_msg, card, reply_markup=stop_markup), loop)

    try:
        dest_path, actual_size, detected_mime = await asyncio.to_thread(
            url_service.stream_url_to_file,
            url=meta.get("url") or url,
            destination_path=local_dest,
            progress_callback=dl_progress,
        )

        up_tracker = utils.ProgressTracker(
            action_name="☁️ Uploading to Google Drive",
            filename=safe_name,
            total_bytes=actual_size,
            target_folder=target_name,
            update_interval=4.0,
        )

        def up_progress(current_bytes: int, total_b: int) -> None:
            pct = (current_bytes / total_b * 100) if total_b > 0 else 0
            _ACTIVE_TRANSFER["status"] = f"Batch {idx}/{total}: Drive upload {pct:.1f}%"
            if up_tracker.should_update():
                body = up_tracker.format_status(current_bytes)
                card = _format_batch_status_header(idx, total, ok_count, fail_count, target_name, safe_name, body)
                asyncio.run_coroutine_threadsafe(_safe_edit_message(status_msg, card, reply_markup=stop_markup), loop)

        uploaded = await asyncio.to_thread(
            drive_service.default_drive_service.upload_file,
            local_path=dest_path,
            filename=safe_name,
            mime_type=detected_mime or mime_type,
            folder_id=target_id,
            progress_callback=up_progress,
        )
        final_name = uploaded.get("name", safe_name)
        view_link = uploaded.get("webViewLink") or drive_service.default_drive_service.build_drive_link(uploaded["id"])
        return final_name, actual_size, view_link
    finally:
        _ACTIVE_TRANSFER.clear()
        try:
            if local_dest.exists():
                local_dest.unlink(missing_ok=True)
            if dest_path and Path(dest_path).exists():
                Path(dest_path).unlink(missing_ok=True)
            for leftover in config.DOWNLOADS_DIR.glob(f"{unique_id}_*"):
                leftover.unlink(missing_ok=True)
        except Exception as clean_err:
            logger.debug("Batch cleanup error for %s: %s", unique_id, clean_err)


async def _run_batch_job(
    client: Client,
    callback: CallbackQuery,
    batch_id: str,
    batch_task: Dict[str, Any],
) -> None:
    """Execute sequential download + Drive upload for a list of URLs."""
    urls: List[str] = batch_task.get("urls", [])
    total = len(urls)
    user_id = callback.from_user.id
    current_target_id, current_target_name = state_manager.get_upload_folder(user_id)
    target_id = current_target_id or batch_task.get("target_id") or config.DRIVE_FOLDER_ID
    target_name = current_target_name or batch_task.get("target_name", "Root")

    stop_markup = InlineKeyboardMarkup([[InlineKeyboardButton("🛑 Stop Batch", callback_data=f"act:batch_stop:{batch_id}")]])
    batch_start = time.time()
    succeeded: List[tuple[str, int, str]] = []
    failed: List[tuple[str, str]] = []
    was_stopped = False

    global _QUEUE_COUNT

    try:
        for idx, url in enumerate(urls, start=1):
            if batch_id in _STOPPED_BATCHES:
                was_stopped = True
                break

            hint_name = utils.sanitize_filename(url_service.extract_filename_hint(url))
            is_queued = TRANSFER_SEMAPHORE.locked()
            if is_queued:
                _QUEUE_COUNT += 1
                pos = _QUEUE_COUNT
                await _safe_edit_message(
                    callback.message,
                    _format_batch_status_header(
                        idx,
                        total,
                        len(succeeded),
                        len(failed),
                        target_name,
                        hint_name,
                        f"⏳ <i>Waiting in transfer queue (#{pos})...</i>",
                    ),
                    reply_markup=stop_markup,
                )

            async with TRANSFER_SEMAPHORE:
                if is_queued:
                    _QUEUE_COUNT = max(0, _QUEUE_COUNT - 1)
                if batch_id in _STOPPED_BATCHES:
                    was_stopped = True
                    break

                try:
                    final_name, actual_size, view_link = await _transfer_one_batch_url(
                        url=url,
                        idx=idx,
                        total=total,
                        ok_count=len(succeeded),
                        fail_count=len(failed),
                        target_id=target_id,
                        target_name=target_name,
                        status_msg=callback.message,
                        stop_markup=stop_markup,
                    )
                    succeeded.append((final_name, actual_size, view_link))
                    try:
                        await client.send_message(
                            chat_id=callback.message.chat.id,
                            text=(
                                f"✅ <b>[{idx}/{total}] Uploaded to Drive</b>\n"
                                f"📄 <code>{html.escape(final_name)}</code> ({utils.format_file_size(actual_size)})\n"
                                f"🔗 <a href='{view_link}'>Open in Google Drive</a>"
                            ),
                            parse_mode=ParseMode.HTML,
                            disable_web_page_preview=True,
                        )
                    except Exception as notify_err:
                        logger.debug("Batch item notification error: %s", notify_err)
                except Exception as exc:
                    logger.warning("Batch item %d/%d failed (%s): %s", idx, total, hint_name, exc)
                    failed.append((hint_name, str(exc)))
    finally:
        _STOPPED_BATCHES.discard(batch_id)

    elapsed = time.time() - batch_start
    title = "🛑 <b>Batch Upload Stopped</b>" if was_stopped else "✅ <b>Batch Upload Finished</b>"
    processed = len(succeeded) + len(failed)
    summary_card = (
        f"{title}\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"📁 <b>Target Folder:</b> <code>{html.escape(target_name)}</code>\n"
        f"📊 <b>Processed:</b> {processed} / {total}\n"
        f"✅ <b>Uploaded:</b> {len(succeeded)}\n"
        f"❌ <b>Failed/Skipped:</b> {len(failed)}\n"
        f"⏱️ <b>Total Time:</b> {utils.format_time(elapsed)}\n"
        "━━━━━━━━━━━━━━━━━━━━"
    )
    await _safe_edit_message(callback.message, summary_card)

    report_lines = [
        f"📋 <b>Batch Summary ({len(succeeded)}/{total} Uploaded)</b>",
        "━━━━━━━━━━━━━━━━━━━━",
    ]
    if succeeded:
        report_lines.append("<b>Uploaded Files:</b>")
        for i, (fname, fsize, flink) in enumerate(succeeded, start=1):
            report_lines.append(
                f"{i}. <a href='{flink}'>{html.escape(fname)}</a> ({utils.format_file_size(fsize)})"
            )
    if failed:
        report_lines.append("")
        report_lines.append("<b>Failed / Unavailable:</b>")
        for i, (fname, err) in enumerate(failed, start=1):
            short_err = utils.truncate_button_text(err, 90)
            report_lines.append(f"{i}. <code>{html.escape(fname)}</code> — <i>{html.escape(short_err)}</i>")

    try:
        await _send_chunked_html(client, callback.message.chat.id, report_lines)
    except Exception as rep_err:
        logger.debug("Could not send batch summary report: %s", rep_err)


@restricted
async def batch_command(client: Client, message: Message) -> None:
    """Handle /batch, /grouplink, /batchurl, /txtlinks for .txt or multi-URL Drive uploads."""
    if message.document:
        await handle_batch_document(client, message)
        return

    if message.reply_to_message:
        replied = message.reply_to_message
        if replied.document:
            await handle_batch_document(client, replied, reply_target=message)
            return
        reply_text = (replied.text or replied.caption or "").strip()
        if reply_text:
            await handle_batch_text(client, message, reply_text)
            return

    raw_text = (message.text or message.caption or "").strip()
    body = re.sub(r"^/\S+\s*", "", raw_text, count=1).strip()
    if body:
        urls = url_service.extract_urls_from_text(body)
        if urls:
            await handle_batch_text(client, message, body)
            return

    state_manager.set_user_action(message.from_user.id, "awaiting_batch_links")
    await message.reply_text(_build_batch_prompt_text(), parse_mode=ParseMode.HTML)


@restricted
async def text_handler(client: Client, message: Message) -> None:
    """Handle conversational text input (e.g. folder creation name, search query, pasted URLs, or rename)."""
    user_action = state_manager.get_user_action(message.from_user.id)
    if not user_action:
        # Check if user sent/pasted one or more HTTP/HTTPS links
        text = (message.text or "").strip()
        urls = url_service.extract_urls_from_text(text)
        if len(urls) > 1:
            await handle_batch_text(client, message, text)
            return
        if len(urls) == 1:
            matched_url = urls[0]
            remainder = text.replace(matched_url, "").strip()
            custom_filename = remainder if remainder else None
            await handle_incoming_url(client, message, matched_url, custom_filename=custom_filename)
            return
        return

    action = user_action.get("action")

    if action == "awaiting_batch_links":
        state_manager.clear_user_action(message.from_user.id)
        await handle_batch_text(client, message, message.text or "")
        return

    if action == "awaiting_url":
        state_manager.clear_user_action(message.from_user.id)
        text = (message.text or "").strip()
        url_match = re.search(r"https?://[^\s]+", text)
        if url_match:
            matched_url = url_match.group(0)
            remainder = text.replace(matched_url, "").strip()
            custom_filename = remainder if remainder else None
            await handle_incoming_url(client, message, matched_url, custom_filename=custom_filename)
        else:
            await message.reply_text("❌ No valid HTTP/HTTPS link detected. Please send a valid link or send /cancel.")
        return

    if action == "awaiting_url_rename":
        action_data = user_action.get("data") or {}
        task_id = action_data.get("task_id")
        orig_msg_id = action_data.get("message_id")
        orig_chat_id = action_data.get("chat_id")
        old_filename = action_data.get("old_filename", "")
        state_manager.clear_user_action(message.from_user.id)

        new_name_raw = (message.text or "").strip()
        if not new_name_raw:
            await message.reply_text("❌ File name cannot be empty. Send /cancel to keep original name.")
            return

        task = url_service.get_pending_task(task_id)
        if not task:
            await message.reply_text("❌ The pending link task has expired. Please send the link again.")
            return

        safe_new_name = utils.sanitize_filename(new_name_raw)
        old_ext = Path(old_filename).suffix
        new_ext = Path(safe_new_name).suffix
        if old_ext and not new_ext:
            safe_new_name = f"{safe_new_name}{old_ext}"

        task["filename"] = safe_new_name
        task["custom_filename"] = True
        url_service.store_pending_task(task_id, task)

        # Update the original confirmation card if possible
        card, markup = _build_url_confirmation_card(task_id, task)
        if orig_chat_id and orig_msg_id:
            try:
                await client.edit_message_text(
                    chat_id=orig_chat_id,
                    message_id=orig_msg_id,
                    text=card,
                    reply_markup=markup,
                    parse_mode=ParseMode.HTML,
                )
            except Exception as edit_err:
                logger.debug("Could not edit original URL card: %s", edit_err)

        # Reply with confirmation and active action buttons
        await message.reply_text(
            "✅ <b>File Name Updated!</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📄 <b>New Name:</b> <code>{html.escape(safe_new_name)}</code>\n"
            f"📦 <b>Size:</b> {utils.format_file_size(task.get('size_bytes')) if task.get('size_bytes', 0) > 0 else 'Dynamic / Stream'}\n"
            f"📁 <b>Target Folder:</b> <code>{html.escape(task.get('target_name', 'Root'))}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 <i>Press <b>Download & Upload to Drive</b> below to proceed.</i>",
            reply_markup=markup,
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "awaiting_folder_name":
        folder_name = (message.text or "").strip()
        action_data = user_action.get("data") or {}
        state_manager.clear_user_action(message.from_user.id)
        if not folder_name:
            await message.reply_text("❌ Folder name cannot be empty.")
            return

        default_id, default_name = state_manager.get_upload_folder(message.from_user.id)
        target_id = action_data.get("parent_id") or default_id
        target_name = action_data.get("parent_name") or default_name
        from_select_mode = bool(action_data.get("from_select_mode", False))
        await _create_folder_and_reply(message, folder_name, target_id, target_name, from_select_mode=from_select_mode)

    elif action == "awaiting_search_query":
        query = message.text.strip()
        state_manager.clear_user_action(message.from_user.id)
        message.text = f"/search {query}"
        await search_command(client, message)


# ---------------- 2 GB MEDIA UPLOAD PIPELINE ---------------- #

async def media_handler(client: Client, message: Message) -> None:
    """Download large media files via MTProto (up to 2 GB) and upload to Google Drive."""
    user = message.from_user
    if not user or user.id not in config.ALLOWED_USER_IDS:
        logger.warning("Unauthorized media upload attempt by user_id=%s", getattr(user, "id", None))
        return

    user_action = state_manager.get_user_action(user.id)
    if user_action and user_action.get("action") == "awaiting_batch_links" and message.document:
        state_manager.clear_user_action(user.id)
        await handle_batch_document(client, message)
        return

    filename = None
    file_size = 0
    mime_type = None

    if message.document:
        doc = message.document
        filename = doc.file_name or f"doc_{message.id}"
        file_size = doc.file_size or 0
        mime_type = doc.mime_type
    elif message.video:
        vid = message.video
        filename = vid.file_name or f"video_{message.id}.mp4"
        file_size = vid.file_size or 0
        mime_type = vid.mime_type or "video/mp4"
    elif message.audio:
        aud = message.audio
        filename = aud.file_name or f"audio_{message.id}.mp3"
        file_size = aud.file_size or 0
        mime_type = aud.mime_type or "audio/mpeg"
    elif message.photo:
        photo = message.photo
        filename = f"photo_{message.id}.jpg"
        file_size = photo.file_size or 0
        mime_type = "image/jpeg"
    elif message.animation:
        anim = message.animation
        filename = anim.file_name or f"animation_{message.id}.mp4"
        file_size = anim.file_size or 0
        mime_type = anim.mime_type or "video/mp4"
    elif message.voice:
        vce = message.voice
        filename = f"voice_{message.id}.ogg"
        file_size = vce.file_size or 0
        mime_type = vce.mime_type or "audio/ogg"
    elif message.video_note:
        vn = message.video_note
        filename = f"videonote_{message.id}.mp4"
        file_size = vn.file_size or 0
        mime_type = "video/mp4"
    else:
        return

    safe_name = utils.sanitize_filename(filename)
    target_id, target_name = state_manager.get_upload_folder(user.id)
    start_time = time.time()

    global _QUEUE_COUNT
    is_queued = TRANSFER_SEMAPHORE.locked()
    if is_queued:
        _QUEUE_COUNT += 1
        pos = _QUEUE_COUNT
        status_msg = await message.reply_text(
            "⏳ <b>Transfer Queued</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📄 <b>File:</b> <code>{html.escape(safe_name)}</code>\n"
            f"📦 <b>Size:</b> {utils.format_file_size(file_size)}\n"
            f"📁 <b>Target:</b> <code>{html.escape(target_name)}</code>\n"
            f"🔄 <b>Queue Position:</b> #{pos}\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            "💡 <i>Will start automatically when active transfer completes.</i>",
            parse_mode=ParseMode.HTML,
        )
    else:
        status_msg = await message.reply_text(
            "⚡ <b>Initiating Transfer...</b>\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"📄 <b>File:</b> <code>{html.escape(safe_name)}</code>\n"
            f"📦 <b>Size:</b> {utils.format_file_size(file_size)}\n"
            f"📁 <b>Target:</b> <code>{html.escape(target_name)}</code>\n"
            "━━━━━━━━━━━━━━━━━━━━",
            parse_mode=ParseMode.HTML,
        )

    unique_id = uuid.uuid4().hex[:8]
    local_dest = config.DOWNLOADS_DIR / f"{unique_id}_{safe_name}"

    async with TRANSFER_SEMAPHORE:
        if is_queued:
            _QUEUE_COUNT = max(0, _QUEUE_COUNT - 1)
            start_time = time.time()
            try:
                await status_msg.edit_text(
                    "⚡ <b>Starting Transfer...</b>\n"
                    "━━━━━━━━━━━━━━━━━━━━\n"
                    f"📄 <b>File:</b> <code>{html.escape(safe_name)}</code>\n"
                    f"📦 <b>Size:</b> {utils.format_file_size(file_size)}\n"
                    f"📁 <b>Target:</b> <code>{html.escape(target_name)}</code>\n"
                    "━━━━━━━━━━━━━━━━━━━━",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

        # Pre-flight check ephemeral disk space
        if file_size > 0:
            is_ok, free_bytes, needed_bytes = utils.check_disk_space(file_size, config.DOWNLOADS_DIR)
            if not is_ok:
                await status_msg.edit_text(
                    f"❌ <b>Transfer Aborted:</b>\n\n"
                    f"Insufficient server disk space on Render.\n"
                    f"• Available: <code>{utils.format_file_size(free_bytes)}</code>\n"
                    f"• Needed: <code>{utils.format_file_size(needed_bytes)}</code>",
                    parse_mode=ParseMode.HTML,
                )
                return

        dl_tracker = utils.ProgressTracker(
            action_name="📥 Downloading from Telegram",
            filename=safe_name,
            total_bytes=file_size,
            target_folder=target_name,
            update_interval=3.5,
        )

        async def dl_progress(current: int, total: int) -> None:
            if dl_tracker.should_update():
                card = dl_tracker.format_status(current)
                try:
                    await status_msg.edit_text(card, parse_mode=ParseMode.HTML)
                except MessageNotModified:
                    pass
                except FloodWait as fw:
                    await asyncio.sleep(fw.value)
                except Exception as e:
                    logger.debug("Download progress edit error: %s", e)

        try:
            # Step 1: Download via MTProto with retry
            downloaded_path = None
            for dl_attempt in range(1, 3):
                try:
                    logger.info("Starting MTProto download for '%s' (attempt %d/2, size=%s)", safe_name, dl_attempt, file_size)
                    downloaded_path = await client.download_media(
                        message=message,
                        file_name=str(local_dest),
                        progress=dl_progress,
                    )
                    if downloaded_path and Path(downloaded_path).exists():
                        break
                except Exception as dl_err:
                    if dl_attempt < 2 and ("timed out" in str(dl_err).lower() or isinstance(dl_err, (TimeoutError, ConnectionError))):
                        logger.warning("MTProto download timed out on attempt 1: %s. Retrying in 2s...", dl_err)
                        await asyncio.sleep(2)
                        continue
                    raise

            if not downloaded_path or not Path(downloaded_path).exists():
                raise FileNotFoundError("Downloaded file was not found on disk.")

            actual_size = Path(downloaded_path).stat().st_size
            logger.info("Downloaded '%s' (%s bytes). Uploading to Drive...", safe_name, actual_size)

            # Step 2: Upload to Google Drive
            loop = asyncio.get_running_loop()
            up_tracker = utils.ProgressTracker(
                action_name="☁️ Uploading to Google Drive",
                filename=safe_name,
                total_bytes=actual_size,
                target_folder=target_name,
                update_interval=3.5,
            )

            def up_progress(current_bytes: int, total_bytes: int) -> None:
                if up_tracker.should_update():
                    card = up_tracker.format_status(current_bytes)

                    async def _update() -> None:
                        try:
                            await status_msg.edit_text(card, parse_mode=ParseMode.HTML)
                        except MessageNotModified:
                            pass
                        except Exception as e:
                            logger.debug("Upload progress edit error: %s", e)

                    asyncio.run_coroutine_threadsafe(_update(), loop)

            uploaded = await asyncio.to_thread(
                drive_service.default_drive_service.upload_file,
                local_path=downloaded_path,
                filename=safe_name,
                mime_type=mime_type,
                folder_id=target_id,
                progress_callback=up_progress,
            )

            view_link = uploaded.get("webViewLink") or drive_service.default_drive_service.build_drive_link(uploaded["id"])
            elapsed = time.time() - start_time

            completion_card = utils.format_completion_card(
                filename=uploaded.get("name", safe_name),
                file_size=actual_size,
                folder_name=target_name,
                elapsed_seconds=elapsed,
                view_link=view_link,
            )

            try:
                await status_msg.edit_text(completion_card, parse_mode=ParseMode.HTML, disable_web_page_preview=False)
            except FloodWait as fw:
                await asyncio.sleep(fw.value)
                await status_msg.edit_text(completion_card, parse_mode=ParseMode.HTML, disable_web_page_preview=False)

            # Send explicit chat notification text message
            try:
                await client.send_message(
                    chat_id=message.chat.id,
                    text=(
                        "🎉 <b>Transfer Complete Notification</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"📄 <b>File:</b> <code>{html.escape(uploaded.get('name', safe_name))}</code>\n"
                        f"📦 <b>Size:</b> {utils.format_file_size(actual_size)}\n"
                        f"📁 <b>Target Folder:</b> <code>{html.escape(target_name)}</code>\n"
                        f"⏱️ <b>Time:</b> {utils.format_time(elapsed)}\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"🔗 <a href='{view_link}'>Open in Google Drive</a>"
                    ),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=False,
                )
            except Exception as notif_err:
                logger.debug("Could not send media completion notification: %s", notif_err)

            logger.info("Completed full transfer for '%s' in %.1fs", safe_name, elapsed)

        except Exception as exc:
            logger.exception("Media transfer failed for '%s': %s", safe_name, exc)
            err_text = html.escape(str(exc))
            try:
                await status_msg.edit_text(
                    f"❌ <b>Transfer Failed:</b>\n\n<code>{err_text}</code>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass

            # Send explicit chat error notification text message
            try:
                await client.send_message(
                    chat_id=message.chat.id,
                    text=(
                        "🚨 <b>Transfer Error Alert</b>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"📄 <b>File:</b> <code>{html.escape(safe_name)}</code>\n"
                        f"⚠️ <b>Error:</b> <code>{err_text}</code>\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        "💡 <i>Please retry or check bot server logs.</i>"
                    ),
                    parse_mode=ParseMode.HTML,
                )
            except Exception as notif_err:
                logger.debug("Could not send media error notification: %s", notif_err)
        finally:
            if local_dest.exists():
                local_dest.unlink(missing_ok=True)
                logger.info("Cleaned up temporary file '%s'", local_dest)
