"""Retained Tk desktop for opt-in regression checks."""
from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import fields, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageTk
from hikami_glossary import CATEGORIES
from legacy.video_player import MediaFoundationPlayer
import app as core
from tkinter import END, BOTH, LEFT, RIGHT, VERTICAL, X, Y, BooleanVar, Canvas, DoubleVar, Menu, StringVar, Text, Tk, Toplevel, colorchooser, filedialog, font as tkfont, messagebox, simpledialog
import ttkbootstrap as ttk

from legacy.character_theme import (
    MUTED, RAIL, STRIPE, SURFACE, UI_COLORS, CharacterArt, OrbitArt,
    PageHeading, WindowInteraction, art_photo, install_theme, navigation_icon, native_window_drag, reveal_art, window_interacting,
)
import contextlib


class DesktopApp:
    def __init__(self, root: Tk):
        self.root = root
        self.root.title(core.APP_NAME)
        self.root.geometry(f"{min(1280, max(1020, root.winfo_screenwidth() - 80))}x{min(820, max(680, root.winfo_screenheight() - 100))}")
        self.root.minsize(1020, 680)
        self.settings_path = core.runtime_root() / "data" / "config.json"
        self.settings = core.Settings.load(self.settings_path)
        self.settings.save(self.settings_path)
        logging.basicConfig(filename=str(self.settings.data_path / "logs" / "app.log"), level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", encoding="utf-8")
        self.db = core.Database(self.settings.data_path / "app.db")
        # 旧登录状态迁入账号页后清除兼容副本，移除账号时不会偷偷使用旧登录。
        if self.settings.bili_cookie.strip():
            try:
                accounts = self.db.list_cookie_accounts()
                legacy_uid = core.parse_cookie(self.settings.bili_cookie).get("DedeUserID")
                existing = next((item for item in accounts if item["cookie"] == self.settings.bili_cookie or (legacy_uid and core.parse_cookie(item["cookie"]).get("DedeUserID") == legacy_uid)), None)
                name = "默认账号"
                while any(item["name"] == name for item in accounts):
                    name += "·"
                account_id = int(existing["id"]) if existing else self.db.upsert_cookie_account(name, self.settings.bili_cookie)
                migrated = replace(self.settings, bili_cookie="", bili_cookie_ciphertext="")
                if not migrated.download_account_id:
                    migrated.download_account_id = account_id
                if not migrated.publish_account_id:
                    migrated.publish_account_id = account_id
                publish_account = self.db.get_cookie_account(migrated.publish_account_id)
                migrated.uploader_uid = core.parse_cookie(publish_account["cookie"]).get("DedeUserID", "") if publish_account else ""
                migrated.save(self.settings_path)
                self.settings = migrated
            except (OSError, sqlite3.Error):
                logging.warning("旧账号迁移未完成，已保留原登录配置，请检查数据目录写入权限。")
        self.events: queue.Queue[dict[str, Any]] = queue.Queue()
        self.service = core.RecorderService(self.settings, self.db, self.events)
        self.selected_recording_id: int | None = None
        self.selected_clip_id: int | None = None
        self.selected_upload_id: int | None = None
        self.selected_task_id: int | None = None
        self.log_lines: list[str] = []
        self.status_var = StringVar(value="正在启动…")
        self.stat_vars = {key: StringVar(value="0") for key in ("rooms", "recordings", "clips", "uploads", "tasks")}
        self._build_ui()
        self._refresh_all()
        self.service.start()
        self.root.after(300, self._drain_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_ui(self) -> None:
        style = install_theme(self.root)
        self.root.configure(background=UI_COLORS["light"])
        desk = ttk.Frame(self.root, style="App.TFrame")
        desk.pack(fill=BOTH, expand=True)
        self.root._window_interaction = WindowInteraction(self.root)
        header = ttk.Frame(desk, padding=(20, 8), style="Header.TFrame")
        header.pack(fill=X)
        self._character_avatar = art_photo(self.root, "app-icon.png", (42, 42))
        ttk.Label(header, image=self._character_avatar, style="HeaderSubtitle.TLabel").pack(side=LEFT, padx=(0, 10))
        ttk.Label(header, text=core.APP_NAME, style="HeaderTitle.TLabel").pack(side=LEFT)
        ttk.Label(header, text="极昼", style="HeaderSubtitle.TLabel").pack(side=LEFT, padx=(24, 0))
        ttk.Button(header, text="立即检查", style="Header.TButton", command=self._check_now).pack(side=RIGHT, padx=(8, 0))
        ttk.Button(header, text="退出", style="Header.TButton", command=self._on_close).pack(side=RIGHT)
        # Only the title/background is draggable; action buttons retain their clicks.
        for widget in (header, *(child for child in header.winfo_children() if isinstance(child, ttk.Label))):
            widget.bind("<ButtonPress-1>", native_window_drag)
        ttk.Frame(desk, height=1, style="HeaderAccent.TFrame").pack(fill=X)

        stats = ttk.Frame(desk, padding=(24, 7), style="App.TFrame")
        stats.pack(fill=X, padx=14, pady=(0, 6))
        for index in range(5):
            stats.columnconfigure(index, weight=1, uniform="metrics")
        stats.rowconfigure(0, weight=1)
        labels = [("rooms", "直播间"), ("recordings", "录播"), ("clips", "切片"), ("uploads", "投稿"), ("tasks", "任务")]
        for index, (key, label) in enumerate(labels):
            box = ttk.Frame(stats, style="App.TFrame")
            box.grid(row=0, column=index, sticky="nsew", padx=(0, 8 if index < len(labels) - 1 else 0))
            ttk.Label(box, text=label, style="DashboardMuted.TLabel").pack(side=LEFT)
            ttk.Label(box, textvariable=self.stat_vars[key], style="StatValue.TLabel").pack(side=LEFT, padx=(10, 0))

        workspace = ttk.Frame(desk, style="App.TFrame")
        workspace.pack(fill=BOTH, expand=True, padx=(14, 18), pady=(0, 8))
        navigation = ttk.Frame(workspace, width=174, padding=(10, 12), style="Rail.TFrame")
        navigation.pack(side=LEFT, fill=Y, padx=(0, 12))
        navigation.pack_propagate(False)
        ttk.Label(navigation, text="创作导航", style="RailTitle.TLabel").pack(anchor="w", padx=8, pady=(4, 12))
        OrbitArt(navigation, width=148, height=54, background=RAIL).pack(side="bottom", fill=X, pady=(6, 2))
        self._navigation_icons = {}
        self.navigation_tree = ttk.Treeview(navigation, show="tree", selectmode="browse", style="Navigation.Treeview")
        self.navigation_tree.column("#0", width=148, minwidth=100, stretch=True)
        self.navigation_tree.tag_configure("group", foreground=MUTED, font=("Microsoft YaHei UI", 9))
        self.navigation_tree.pack(fill=BOTH, expand=True)
        self.navigation_tree.bind("<Configure>", self._fit_navigation)
        for group, label, names in (("production", "视频制作", ("工作台", "直播间", "录播与总结", "切片", "投稿")), ("manage", "管理", ("任务", "账号", "设置"))):
            self.navigation_tree.insert("", END, iid=group, text=label, open=True, tags=("group",))
            for name in names:
                self._navigation_icons[name] = (navigation_icon(self.root, name), navigation_icon(self.root, name, selected=True))
                self.navigation_tree.insert(group, END, iid=name, text=name, image=self._navigation_icons[name][0])
        style.layout("Workspace.TNotebook", [("Notebook.client", {"sticky": "nswe"})])
        style.layout("Workspace.TNotebook.Tab", [])
        style.configure("Workspace.TNotebook", borderwidth=0, bordercolor=UI_COLORS["bg"], lightcolor=UI_COLORS["bg"], darkcolor=UI_COLORS["bg"])
        self.notebook = ttk.Notebook(workspace, style="Workspace.TNotebook")
        # ttkbootstrap normalizes unknown prefixes in constructor styles.
        # Set this local layout directly so only the main tab strip is hidden.
        self.notebook.tk.call(self.notebook._w, "configure", "-style", "Workspace.TNotebook")
        self.notebook.pack(side=LEFT, fill=BOTH, expand=True)
        self._build_dashboard_tab()
        self._build_rooms_tab()
        self._build_recordings_tab()
        self._build_clips_tab()
        self._build_uploads_tab()
        self._build_tasks_tab()
        self._build_accounts_tab()
        self._build_settings_tab()
        self.navigation_tree.selection_set("工作台")
        self.navigation_tree.bind("<<TreeviewSelect>>", lambda _event: self._select_notebook_tab(self.navigation_tree.selection()[0]) if self.navigation_tree.selection() else None)
        self.notebook.bind("<<NotebookTabChanged>>", self._sync_navigation)

        log_frame = ttk.Frame(desk, padding=(14, 0, 14, 4), style="App.TFrame")
        log_frame.pack(side="bottom", fill=X, before=workspace, padx=14, pady=(0, 8))
        self.log_visible_var = BooleanVar(value=False)
        status_line = ttk.Frame(log_frame, style="App.TFrame")
        status_line.pack(fill=X, pady=(0, 4))
        ttk.Checkbutton(status_line, text="运行日志", style="App.TCheckbutton", variable=self.log_visible_var, command=self._toggle_log).pack(side=RIGHT)
        self.status_label = ttk.Label(status_line, textvariable=self.status_var, style="DashboardMuted.TLabel", width=1)
        self.status_label.pack(side=LEFT, fill=X, expand=True, padx=(0, 16))
        self.log_clip = ttk.Frame(log_frame, height=1, style="Card.TFrame")
        self.log_clip.pack_propagate(False)
        self.log_text = Text(self.log_clip, height=4, wrap="word", state="disabled", font=("Consolas", 9), bg=SURFACE, fg=UI_COLORS["fg"], insertbackground=UI_COLORS["primary"], relief="flat", borderwidth=0, highlightthickness=0, padx=10, pady=7)

    def _toggle_log(self) -> None:
        showing = self.log_visible_var.get()
        start = self.log_clip.winfo_height() if self.log_clip.winfo_manager() else 0
        target = self.log_text.winfo_reqheight() + 8 if showing else 0
        if showing:
            self.log_clip.configure(height=max(1, start))
            self.log_clip.pack(fill=X)
            self.log_text.pack(fill=BOTH, expand=True, padx=8, pady=4)

        def resize(progress):
            self.log_clip.configure(height=max(1, round(start + (target - start) * progress)))
            if progress == 1 and not showing:
                self.log_text.pack_forget()
                self.log_clip.pack_forget()

        self.root._motion.run("log-disclosure", resize, 180 if showing else 140)

    def _build_dashboard_tab(self) -> None:
        """Build the first-screen workflow hub for the common daily path."""
        tab = ttk.Frame(self.notebook, padding=(0, 0, 0, 0), style="App.TFrame")
        self.notebook.add(tab, text="工作台")

        self.character_art = CharacterArt(tab)
        self.character_art.pack(fill=X, pady=(0, 12))
        intro = self.character_art.intro
        ttk.Label(intro, text="切片工作台", style="DashboardTitle.TLabel").pack(anchor="w")
        self.dashboard_hint_var = StringVar(value="录播结束后，自动处理会完成 AI 回顾、选片，并按设置投稿，风险稿件仅自己可见。")
        hint = ttk.Label(intro, textvariable=self.dashboard_hint_var, style="Muted.TLabel", wraplength=520, justify="left")
        hint.pack(fill=X, pady=(6, 0))
        intro.bind("<Configure>", lambda event: hint.configure(wraplength=max(200, event.width)), add="+")
        self.dashboard_status_var = StringVar(value="正在读取工作台状态…")
        ttk.Label(intro, textvariable=self.dashboard_status_var, style="DashboardStatus.TLabel").pack(anchor="w", pady=(7, 0))

        actions = ttk.Frame(intro, style="Hero.TFrame")
        actions.pack(fill=X, pady=(14, 0))
        ttk.Button(actions, text="添加直播间", bootstyle="primary", command=self._add_room).pack(side=LEFT, padx=(0, 8))
        ttk.Button(actions, text="导入媒体", bootstyle="secondary-outline", command=self._import_media).pack(side=LEFT, padx=(0, 8))
        ttk.Button(actions, text="发现回放", bootstyle="secondary-outline", command=self._discover_replays).pack(side=LEFT, padx=(0, 8))
        ttk.Button(actions, text="查看切片", bootstyle="secondary-outline", command=lambda: self._select_notebook_tab("切片")).pack(side=LEFT)

        pipeline = ttk.Frame(tab, padding=(12, 6), style="Card.TFrame")
        pipeline.pack(fill=X, pady=(0, 12))
        stages = [
            ("01", "录制监控", "添加房间，等待开播", "直播间"),
            ("02", "AI 回顾", "转写、总结、找高光", "录播与总结"),
            ("03", "选片与封面", "核对标题、画面和风险", "切片"),
            ("04", "投稿队列", "字段自动生成，按队列发布", "投稿"),
        ]
        for index, (number, title, description, target) in enumerate(stages):
            pipeline.columnconfigure(index, weight=1, uniform="stages")
            stage = ttk.Frame(pipeline, padding=(8, 0), style="Surface.TFrame")
            stage.grid(row=0, column=index, sticky="nsew", padx=(0 if index == 0 else 8, 0))
            ttk.Button(stage, text=f"{number}  {title}", image=self._navigation_icons[target][0], compound="left", style="Mint.Pipeline.TButton" if index % 2 == 0 else "Blue.Pipeline.TButton", command=lambda name=target: self._select_notebook_tab(name)).pack(fill=X, pady=(2, 0))
            caption = ttk.Label(stage, text=description, style="MintMuted.TLabel" if index % 2 == 0 else "BlueMuted.TLabel", wraplength=170, justify="left")
            caption.pack(fill=X, pady=(2, 0))
            stage.bind("<Configure>", lambda event, label=caption: label.configure(wraplength=max(80, event.width - 16)))

        lower = ttk.Frame(tab, style="App.TFrame")
        lower.pack(fill=BOTH, expand=True)
        lower.columnconfigure(0, weight=3, uniform="overview")
        lower.columnconfigure(1, weight=2, uniform="overview")
        lower.rowconfigure(0, weight=1)
        recent = ttk.Frame(lower, padding=14, style="Card.TFrame")
        recent.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
        recent_header = ttk.Frame(recent, style="Surface.TFrame")
        recent_header.pack(fill=X, pady=(0, 10))
        ttk.Label(recent_header, text="最近生成的切片", style="Section.TLabel").pack(side=LEFT)
        ttk.Button(recent_header, text="查看全部", style="Inline.TButton", command=lambda: self._select_notebook_tab("切片")).pack(side=RIGHT)
        self.dashboard_clip_tree, _ = self._tree_with_scroll(recent, [("id", "ID", 38), ("title", "标题", 220), ("duration", "时长", 62), ("review", "风险", 72), ("status", "渲染", 72)], 8, "还没有生成切片\n添加直播间或导入媒体，从第一段录播开始。")
        self.dashboard_clip_tree.bind("<Double-1>", lambda _event: self._open_dashboard_clip())
        queue_frame = ttk.Frame(lower, padding=14, style="Card.TFrame")
        queue_frame.grid(row=0, column=1, sticky="nsew")
        queue_header = ttk.Frame(queue_frame, style="Surface.TFrame")
        queue_header.pack(fill=X, pady=(0, 10))
        ttk.Label(queue_header, text="最近任务", style="Section.TLabel").pack(side=LEFT)
        ttk.Button(queue_header, text="查看全部", style="Inline.TButton", command=lambda: self._select_notebook_tab("任务")).pack(side=RIGHT)
        self.dashboard_task_tree, _ = self._tree_with_scroll(queue_frame, [("kind", "类型", 54), ("status", "状态", 68), ("progress", "进度", 58), ("message", "当前步骤", 180)], 8, "暂无处理任务\n下载、分析和投稿进度会显示在这里。")

        ttk.Label(tab, text="自动投稿遇到风险时仅自己可见，明确禁止传播的内容不会投稿。", style="DashboardMuted.TLabel").pack(anchor="w", pady=(12, 0))

    def _open_dashboard_clip(self) -> None:
        iid = self._selected_iid(self.dashboard_clip_tree)
        if not iid:
            return
        self._select_notebook_tab("切片")
        if self.clip_tree.exists(iid):
            self.clip_tree.selection_set(iid)
            self.clip_tree.see(iid)
            self._on_clip_selected()

    @staticmethod
    def _tree_with_scroll(parent: ttk.Frame, columns: list[tuple[str, str, int]], height: int = 16, empty_text: str = "暂无记录") -> tuple[ttk.Treeview, ttk.Scrollbar]:
        host = parent.winfo_toplevel().style.lookup(str(parent["style"]) or "TFrame", "background")
        inset = host == UI_COLORS["bg"]
        container = ttk.Frame(parent, width=1, height=1, padding=10 if inset else 0, style="Card.TFrame" if inset else "Surface.TFrame")
        container.pack(fill=BOTH, expand=True)
        # 表格宽度由所在面板决定；过长列用原生横向滚动查看，不挤走相邻详情。
        container.grid_propagate(False)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(0, weight=1)
        tree = ttk.Treeview(container, columns=[item[0] for item in columns], show="headings", height=height, selectmode="browse")
        for name, heading, width in columns:
            tree.heading(name, text=heading)
            tree.column(name, width=width, minwidth=min(width, 140), stretch=name in {"title", "message", "error", "reason", "name"}, anchor="w")
        scrollbar = ttk.Scrollbar(container, orient=VERTICAL, command=tree.yview)
        horizontal = ttk.Scrollbar(container, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=scrollbar.set, xscrollcommand=horizontal.set)
        tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal.grid(row=1, column=0, sticky="ew")
        tree.tag_configure("stripe", background=STRIPE)
        tree._empty_label = ttk.Label(tree, text=empty_text, style="Empty.TLabel", justify="center", anchor="center", compound="top", wraplength=280)

        def fit_empty(event):
            label = tree._empty_label
            label.configure(wraplength=max(120, event.width - 32), image="")
            # Reserve the table heading and native scrollbars; short panels retain
            # the action guidance and never squeeze in decorative artwork.
            available = event.height - 48
            if event.height >= 170 and label.winfo_reqheight() + 64 <= available:
                label.configure(image=tree.winfo_toplevel()._empty_art)

        tree.bind("<Configure>", fit_empty)
        DesktopApp._update_table_state(tree)
        return tree, scrollbar

    @staticmethod
    def _update_table_state(tree: ttk.Treeview) -> None:
        items = tree.get_children()
        for index, item in enumerate(items):
            tree.item(item, tags=("stripe",) if index % 2 else ())
        if items:
            tree._empty_label.place_forget()
        else:
            tree._empty_label.place(relx=0.5, rely=0.5, y=18, anchor="center", relwidth=0.9)

    def _build_rooms_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10, style="App.TFrame")
        self.notebook.add(tab, text="直播间")
        PageHeading(tab, "直播间").pack(fill=X, pady=(0, 10))
        toolbar = ttk.Frame(tab, style="Toolbar.TFrame")
        toolbar.pack(fill=X, pady=(0, 8))
        ttk.Button(toolbar, text="添加直播间", bootstyle="primary", command=self._add_room).pack(side=LEFT)
        ttk.Button(toolbar, text="启用/停用", bootstyle="secondary-outline", command=self._toggle_room).pack(side=LEFT, padx=8)
        ttk.Button(toolbar, text="主播配置", bootstyle="secondary-outline", command=self._edit_room).pack(side=LEFT)
        ttk.Button(toolbar, text="立即录制", bootstyle="primary-outline", command=self._manual_start).pack(side=LEFT, padx=(20, 8))
        ttk.Button(toolbar, text="停止录制", bootstyle="secondary-outline", command=self._manual_stop).pack(side=LEFT)
        ttk.Button(toolbar, text="移除", bootstyle="danger-outline", command=self._remove_room).pack(side=RIGHT)
        ttk.Label(tab, text="启用监控后自动录制；开播结束会进入 AI 回顾和切片流程。", style="DashboardMuted.TLabel").pack(anchor="w", pady=(0, 12))
        self.room_tree, _ = self._tree_with_scroll(tab, [("room_id", "房间号", 110), ("name", "名称", 170), ("enabled", "监控", 70), ("status", "状态", 90), ("title", "当前标题", 360), ("checked", "最近检查", 170)], 18, "还没有添加直播间\n点击「添加直播间」，填写 B 站房间号。")

    def _build_recordings_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10, style="App.TFrame")
        self.notebook.add(tab, text="录播与总结")
        PageHeading(tab, "录播与总结").pack(fill=X, pady=(0, 10))
        toolbar = ttk.Frame(tab, style="Toolbar.TFrame")
        toolbar.pack(fill=X, pady=(0, 8))
        self.reanalyze_button = ttk.Button(toolbar, text="重新 AI 总结切片", bootstyle="primary-outline", command=self._reanalyze_recording, state="disabled")
        self.reanalyze_button.grid(row=0, column=0, sticky="w")
        paned = ttk.Panedwindow(tab, orient="horizontal")
        paned.pack(fill=BOTH, expand=True)
        left = ttk.Frame(paned, padding=(0, 0, 8, 0))
        right = ttk.Frame(paned, padding=(8, 0, 0, 0))
        paned.add(left, weight=3)
        paned.add(right, weight=2)
        paned.bind("<Configure>", lambda event: paned.sashpos(0, int(event.width * 0.48)))
        self.recording_tree, _ = self._tree_with_scroll(left, [("id", "ID", 45), ("title", "标题", 240), ("status", "状态", 85), ("duration", "时长", 80), ("source", "来源", 65), ("room", "房间", 80), ("started", "开始时间", 155)], 18, "还没有录播\n在直播间下载回放，或在工作台导入本地媒体。")
        self.recording_tree.bind("<<TreeviewSelect>>", lambda _event: self._on_recording_selected())
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=3, uniform="recap")
        right.rowconfigure(1, weight=2, uniform="recap")
        summary_section = ttk.Frame(right)
        summary_section.grid(row=0, column=0, sticky="nsew", pady=(0, 12))
        summary_section.pack_propagate(False)
        highlights_section = ttk.Frame(right)
        highlights_section.grid(row=1, column=0, sticky="nsew")
        highlights_section.pack_propagate(False)
        ttk.Label(summary_section, text="直播总结", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w")
        summary_frame = ttk.Frame(summary_section, style="Surface.TFrame")
        summary_frame.pack(fill=BOTH, expand=True, pady=(8, 0))
        self.summary_text = Text(summary_frame, height=8, width=1, wrap="word", state="disabled", bg=SURFACE, fg=UI_COLORS["fg"], insertbackground=UI_COLORS["primary"], relief="flat", borderwidth=0, highlightthickness=1, highlightbackground=UI_COLORS["border"], highlightcolor=UI_COLORS["primary"], padx=14, pady=12, spacing1=3, spacing3=5, font=("Microsoft YaHei UI", 10))
        summary_scroll = ttk.Scrollbar(summary_frame, orient=VERTICAL, command=self.summary_text.yview)
        summary_scroll.pack(side=RIGHT, fill=Y)
        self.summary_text.configure(yscrollcommand=summary_scroll.set, state="normal")
        self.summary_text.insert("1.0", "选择左侧录播，查看整场总结与高光。")
        self.summary_text.configure(state="disabled")
        self.summary_text.pack(side=LEFT, fill=BOTH, expand=True)
        ttk.Label(highlights_section, text="高光列表", font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", pady=(0, 8))
        self.highlight_tree, _ = self._tree_with_scroll(highlights_section, [("start", "开始", 75), ("end", "结束", 75), ("score", "评分", 60), ("confidence", "置信度", 75), ("title", "标题", 150), ("review", "风险", 110), ("reason", "选取理由", 300)], 10)

    def _build_tasks_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10, style="App.TFrame")
        self.notebook.add(tab, text="任务")
        PageHeading(tab, "任务").pack(fill=X, pady=(0, 10))
        toolbar = ttk.Frame(tab, style="Toolbar.TFrame")
        toolbar.pack(fill=X, pady=(0, 8))
        ttk.Button(toolbar, bootstyle="secondary-outline", text="刷新", command=self._refresh_tasks).pack(side=LEFT)
        ttk.Button(toolbar, bootstyle="secondary-outline", text="取消选中", command=self._cancel_selected_task).pack(side=LEFT, padx=6)
        ttk.Button(toolbar, bootstyle="secondary-outline", text="重试选中", command=self._retry_selected_task).pack(side=LEFT)
        ttk.Button(toolbar, bootstyle="secondary-outline", text="批量重试失败", command=self._retry_failed_tasks).pack(side=LEFT, padx=6)
        ttk.Label(tab, text="下载、分析、切片和投稿均保留进度，重启后可恢复。", style="DashboardMuted.TLabel").pack(anchor="w", pady=(0, 12))
        self.task_tree, _ = self._tree_with_scroll(tab, [("id", "ID", 55), ("kind", "类型", 130), ("status", "状态", 90), ("progress", "进度", 75), ("message", "消息", 360), ("attempts", "次数", 60), ("updated", "更新时间", 170), ("error", "错误", 360)], 18)
        self.task_tree.bind("<<TreeviewSelect>>", lambda _event: self._on_task_selected())

    def _build_clips_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10, style="App.TFrame")
        self.notebook.add(tab, text="切片")
        toolbar = ttk.Frame(tab, style="App.TFrame")
        toolbar.pack(fill=X, pady=(0, 8))
        PageHeading(toolbar, "切片").pack(side=LEFT, fill=X, expand=True, padx=(0, 12))
        paned = ttk.Panedwindow(tab, orient="horizontal")
        paned.pack(fill=BOTH, expand=True)
        left = ttk.Frame(paned, padding=(0, 0, 8, 0))
        self.clip_details = ttk.Notebook(paned)
        paned.add(left, weight=1)
        paned.add(self.clip_details, weight=1)
        paned.bind("<Configure>", lambda event: paned.sashpos(0, int(event.width * 0.42)))
        preview = ttk.Frame(self.clip_details, padding=12, style="Surface.TFrame")
        self.clip_details.add(preview, text="成品预览")
        self.clip_preview_label = ttk.Label(preview, text="选择左侧切片，查看封面与选题依据", anchor="center", style="AccountMuted.TLabel", wraplength=300, padding=(8, 16))
        self.clip_preview_label.pack(fill=X, pady=(0, 10))
        self.clip_preview_label.bind("<Configure>", lambda _event: self._render_clip_preview())
        self.clip_preview_title = StringVar(value="还没有选择切片")
        self.clip_preview_title_label = ttk.Label(preview, textvariable=self.clip_preview_title, style="Section.TLabel", wraplength=460)
        self.clip_preview_title_label.pack(fill=X)
        self.clip_preview_info = StringVar(value="生成后可直接预览封面、播放视频，并查看 AI 复核结果。")
        self.clip_preview_info_label = ttk.Label(preview, textvariable=self.clip_preview_info, style="AccountMuted.TLabel", wraplength=460, justify="left")
        self.clip_preview_info_label.pack(fill=X, pady=8)
        preview.bind("<Configure>", lambda event: (self.clip_preview_title_label.configure(wraplength=max(180, event.width - 24)), self.clip_preview_info_label.configure(wraplength=max(180, event.width - 24)), self._render_clip_preview()))
        self.clip_evidence_text = Text(preview, height=5, width=1, wrap="word", state="disabled", relief="flat", font=("Microsoft YaHei UI", 10), bg=SURFACE, fg=UI_COLORS["fg"], spacing1=3, spacing3=4)
        self.clip_evidence_text.pack(fill=BOTH, expand=True)
        actions = ttk.Frame(preview, style="Surface.TFrame")
        actions.pack(side="bottom", fill=X, pady=(10, 0), before=self.clip_preview_label)
        self.clip_preview_actions = []
        for text, callback, bootstyle in (("播放视频", self._play_clip, "secondary-outline"), ("查看候选画面", self._open_cover_candidates, "secondary-outline"), ("加入投稿队列", self._enqueue_clip, "primary")):
            button = ttk.Button(actions, text=text, command=callback, bootstyle=bootstyle, state="disabled")
            button.pack(side=RIGHT if text == "加入投稿队列" else LEFT, padx=(0, 6))
            self.clip_preview_actions.append(button)
        right = ttk.Frame(self.clip_details, padding=12, style="Surface.TFrame")
        self.clip_video_panel = right
        self.clip_details.add(right, text="视频播放")
        self.clip_tree, _ = self._tree_with_scroll(left, [("id", "ID", 40), ("title", "标题", 235), ("duration", "时长", 75), ("status", "状态", 80)], 18)
        for key, width in (("id", 38), ("duration", 68), ("status", 72)):
            self.clip_tree.column(key, width=width, minwidth=width, stretch=False)
        self.clip_tree.column("title", minwidth=120, stretch=True)
        self.clip_tree.bind("<<TreeviewSelect>>", lambda _event: self._on_clip_selected())
        video_title = ttk.Label(right, textvariable=self.clip_preview_title, style="Section.TLabel", wraplength=460)
        video_title.pack(fill=X, pady=(0, 10))
        self.clip_video_surface = Canvas(right, background="#000000", height=270, highlightthickness=0, takefocus=True)
        self.clip_video_surface.pack(fill=BOTH, expand=True)
        controls = ttk.Frame(right, style="Surface.TFrame")
        controls.pack(fill=X, pady=(10, 0))
        controls.columnconfigure(1, weight=1)
        self.clip_seek_var = DoubleVar(value=0)
        self.clip_seek = ttk.Scale(controls, from_=0, to=1, variable=self.clip_seek_var, state="disabled")
        self.clip_seek.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 10))
        self.clip_seek.bind("<ButtonPress-1>", lambda _event: setattr(self, "_clip_seeking", True))
        self.clip_seek.bind("<ButtonRelease-1>", self._seek_clip_video)
        for key in ("Left", "Right", "Home", "End"):
            self.clip_seek.bind(f"<KeyRelease-{key}>", self._seek_clip_video)
        self.clip_play_button = ttk.Button(controls, text="播放", width=7, bootstyle="primary", command=self._toggle_clip_video, state="disabled")
        self.clip_play_button.grid(row=1, column=0, sticky="w")
        self.clip_time_var = StringVar(value="00:00 / 00:00")
        ttk.Label(controls, textvariable=self.clip_time_var, style="AccountMuted.TLabel").grid(row=1, column=1, sticky="w", padx=10)
        ttk.Label(controls, text="音量", style="AccountMuted.TLabel").grid(row=1, column=2, padx=(0, 6))
        self.clip_volume_var = DoubleVar(value=70)
        ttk.Scale(controls, from_=0, to=100, variable=self.clip_volume_var, length=85, command=self._set_clip_volume).grid(row=1, column=3, sticky="e")
        self.clip_video_status = StringVar(value="选择左侧切片，在这里查看视频。")
        video_status = ttk.Label(right, textvariable=self.clip_video_status, style="AccountMuted.TLabel", wraplength=460)
        video_status.pack(fill=X, pady=(8, 0))
        right.bind("<Configure>", lambda event: (video_title.configure(wraplength=max(180, event.width - 24)), video_status.configure(wraplength=max(180, event.width - 24))))
        self._clip_player: MediaFoundationPlayer | None = None
        self._clip_video_key = None
        self._clip_video_after = None
        self._clip_seeking = self._clip_autoplay = False
        self.clip_video_surface.bind("<Configure>", self._repaint_clip_video)
        self.clip_video_surface.bind("<Expose>", self._repaint_clip_video)
        self.clip_video_surface.bind("<Unmap>", self._pause_clip_video)
        self.clip_video_surface.bind("<Destroy>", lambda _event: self._dispose_clip_video())
        self.clip_video_surface.bind("<space>", lambda _event: self._toggle_clip_video() or "break")

    def _build_uploads_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10, style="App.TFrame")
        self.notebook.add(tab, text="投稿")
        PageHeading(tab, "投稿").pack(fill=X, pady=(0, 10))
        toolbar = ttk.Frame(tab, style="Toolbar.TFrame")
        toolbar.pack(fill=X, pady=(0, 8))
        ttk.Button(toolbar, text="投稿选中", bootstyle="primary", command=self._submit_selected).pack(side=LEFT)
        ttk.Button(toolbar, text="重试失败任务", bootstyle="secondary-outline", command=self._retry_selected).pack(side=LEFT, padx=8)
        ttk.Button(toolbar, text="检查 Bilibili 登录", bootstyle="secondary-outline", command=self._check_login).pack(side=LEFT)
        ttk.Label(tab, text="投稿前请在「账号」页扫码登录；可见范围按设置保存。", style="DashboardMuted.TLabel").pack(anchor="w", pady=(0, 12))
        paned = ttk.Panedwindow(tab, orient="horizontal")
        paned.pack(fill=BOTH, expand=True)
        left = ttk.Frame(paned, padding=(0, 0, 8, 0))
        right = ttk.LabelFrame(paned, text="投稿字段（可编辑）", padding=12, style="Surface.TLabelframe")
        paned.add(left, weight=4)
        paned.add(right, weight=1)
        paned.bind("<Configure>", lambda event: paned.sashpos(0, int(event.width * 0.58)))
        self.upload_tree, _ = self._tree_with_scroll(left, [("id", "ID", 45), ("title", "标题", 240), ("status", "状态", 100), ("bvid", "BV 号", 140), ("clip", "切片", 60), ("attempts", "次数", 60), ("error", "错误", 420)], 20, "投稿队列为空\n在「切片」页选中成片，加入投稿队列。")
        self.upload_tree.bind("<<TreeviewSelect>>", lambda _event: self._on_upload_selected())
        ttk.Label(right, text="标题").grid(row=0, column=0, sticky="w", padx=(0, 12), pady=(0, 10))
        self.upload_title_var = StringVar()
        ttk.Entry(right, textvariable=self.upload_title_var, width=18).grid(row=0, column=1, sticky="ew", pady=(0, 10))
        ttk.Label(right, text="简介").grid(row=1, column=0, sticky="nw", padx=(0, 12), pady=4)
        self.upload_description_text = Text(right, height=6, width=1, wrap="word", bg=SURFACE, fg=UI_COLORS["fg"], insertbackground=UI_COLORS["primary"], relief="flat", borderwidth=0, highlightthickness=1, highlightbackground=UI_COLORS["border"], highlightcolor=UI_COLORS["primary"], padx=10, pady=8, font=("Microsoft YaHei UI", 10))
        self.upload_description_text.grid(row=1, column=1, sticky="nsew", pady=(0, 10))
        ttk.Label(right, text="标签\n空格或逗号分隔", font=("Microsoft YaHei UI", 9)).grid(row=2, column=0, sticky="w", padx=(0, 12), pady=(0, 10))
        self.upload_tags_var = StringVar()
        ttk.Entry(right, textvariable=self.upload_tags_var, width=18).grid(row=2, column=1, sticky="ew", pady=(0, 10))
        ttk.Label(right, text="分区 tid").grid(row=3, column=0, sticky="w", padx=(0, 12), pady=(0, 10))
        self.upload_tid_var = StringVar()
        ttk.Entry(right, textvariable=self.upload_tid_var, width=10).grid(row=3, column=1, sticky="w", pady=(0, 10))
        ttk.Button(right, text="保存字段", bootstyle="primary", command=self._save_upload_fields).grid(row=4, column=0, columnspan=2, sticky="ew", pady=4)
        field_hint = ttk.Label(right, text="投稿字段已自动生成，可按需修改；发布成功会回填 BV 号。", style="Muted.TLabel", wraplength=240, justify="left")
        field_hint.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(10, 2))
        right.bind("<Configure>", lambda event: field_hint.configure(wraplength=max(160, event.width - 28)))
        right.columnconfigure(1, weight=1)
        right.rowconfigure(1, weight=1, minsize=96)

    def _build_accounts_tab(self) -> None:
        tab = ttk.Frame(self.notebook, padding=10, style="App.TFrame")
        self.notebook.add(tab, text="账号")
        header = ttk.Frame(tab, style="App.TFrame")
        header.pack(fill=X, pady=(0, 8))
        self.account_count_var = StringVar(value="账号")
        PageHeading(header, "账号", textvariable=self.account_count_var).pack(side=LEFT, fill=X, expand=True, padx=(0, 12))
        ttk.Button(header, text="添加账号", style="AccountAction.TButton", command=self._add_account).pack(side=RIGHT)
        ttk.Label(tab, text="使用 Bilibili App 扫码登录，登录状态会自动保存在本机。", style="DashboardMuted.TLabel").pack(anchor="w", pady=(0, 16))
        defaults = ttk.Frame(tab, padding=14, style="Surface.TFrame")
        defaults.pack(fill=X, pady=(0, 16))
        self.account_choice_vars = {role: StringVar() for role in ("download", "publish")}
        self.account_choices: dict[str, dict[str, int]] = {}
        self.account_combos: list[tuple[str, ttk.Combobox]] = []
        for column, (role, label) in enumerate((("download", "录制与下载账号"), ("publish", "投稿账号"))):
            group = ttk.Frame(defaults, style="Surface.TFrame")
            group.grid(row=0, column=column, sticky="ew", padx=(0, 24 if column == 0 else 0))
            defaults.columnconfigure(column, weight=1, uniform="accounts")
            ttk.Label(group, text=label, style="AccountText.TLabel").pack(anchor="w", pady=(0, 5))
            combo = ttk.Combobox(group, textvariable=self.account_choice_vars[role], state="readonly", width=28)
            combo.pack(fill=X)
            combo.bind("<<ComboboxSelected>>", lambda _event, target=role: self._select_account(target))
            self.account_combos.append((role, combo))
        ttk.Separator(tab).pack(fill=X, pady=(0, 8))
        list_frame = ttk.Frame(tab, style="Surface.TFrame")
        list_frame.pack(fill=BOTH, expand=True)
        self.accounts_canvas = Canvas(list_frame, width=1, height=1, highlightthickness=0, background=SURFACE)
        scrollbar = ttk.Scrollbar(list_frame, orient=VERTICAL, command=self.accounts_canvas.yview)
        self.accounts_body = ttk.Frame(self.accounts_canvas, style="Surface.TFrame")
        canvas_window = self.accounts_canvas.create_window((0, 0), window=self.accounts_body, anchor="nw")
        self.accounts_canvas.configure(yscrollcommand=scrollbar.set)
        self.accounts_body.bind("<Configure>", lambda _event: self.accounts_canvas.configure(scrollregion=self.accounts_canvas.bbox("all")))
        self.accounts_canvas.bind("<Configure>", lambda event: self.accounts_canvas.itemconfigure(canvas_window, width=event.width))
        self.accounts_canvas.bind("<MouseWheel>", lambda event: self.accounts_canvas.yview_scroll(-int(event.delta / 120), "units"))
        self.accounts_canvas.pack(side=LEFT, fill=BOTH, expand=True)
        scrollbar.pack(side=RIGHT, fill=Y)
        self._account_images: list[ImageTk.PhotoImage] = []
        self._accounts_signature: Any = None

    def _build_settings_tab(self) -> None:
        outer = ttk.Frame(self.notebook, padding=10, style="App.TFrame")
        self.notebook.add(outer, text="设置")
        PageHeading(outer, "设置").pack(fill=X, pady=(0, 10))
        navigation = ttk.Frame(outer, padding=(0, 0, 12, 0), style="App.TFrame", width=190)
        navigation.pack(side=LEFT, fill=Y)
        navigation.pack_propagate(False)
        content = ttk.Frame(outer, style="Surface.TFrame")
        content.pack(side=LEFT, fill=BOTH, expand=True)
        ttk.Label(navigation, text="常用配置置顶，其他选项\n按模块收纳。", style="NavMuted.TLabel", justify="left").pack(anchor="w", padx=6, pady=(0, 10))
        ttk.Separator(navigation, orient="horizontal").pack(fill=X, padx=6, pady=(0, 8))
        category_list = ttk.Treeview(navigation, show="tree", selectmode="browse", height=12, style="SettingsNav.Treeview")
        categories = [
            ("basic", "基础与自动化"),
            ("media", "字幕与封面"),
            ("ai", "语音与 AI"),
            ("advanced", "高级设置"),
        ]
        for category_id, title in categories:
            category_list.insert("", END, iid=category_id, text=title)
        category_list.column("#0", width=154, minwidth=140, stretch=False)
        category_list.pack(fill=BOTH, expand=True)
        self._settings_category_list = category_list

        page_stack = ttk.Frame(content)
        page_stack.pack(fill=BOTH, expand=True)
        pages: dict[str, ttk.Frame] = {}

        for category_id, _title in categories:
            page = ttk.Frame(page_stack, style="Surface.TFrame")
            pages[category_id] = page
            canvas = Canvas(page, highlightthickness=0, borderwidth=0, background=SURFACE)
            scrollbar = ttk.Scrollbar(page, orient=VERTICAL, command=canvas.yview)
            body = ttk.Frame(canvas, padding=(22, 16, 28, 26), style="Surface.TFrame")
            canvas_window = canvas.create_window((0, 0), window=body, anchor="nw")
            canvas.configure(yscrollcommand=scrollbar.set)
            body.bind("<Configure>", lambda _event, target=canvas: target.configure(scrollregion=target.bbox("all")))
            canvas.bind("<Configure>", lambda event, target=canvas, item=canvas_window: target.itemconfigure(item, width=event.width))
            canvas.pack(side=LEFT, fill=BOTH, expand=True)
            scrollbar.pack(side=RIGHT, fill=Y)
            page._settings_canvas = canvas  # type: ignore[attr-defined]
            page._settings_body = body  # type: ignore[attr-defined]

        def show_category(category_id: str) -> None:
            for page in pages.values():
                page.pack_forget()
            selected_page = pages.get(category_id, pages["basic"])
            selected_page.pack(fill=BOTH, expand=True)
            selected_page._settings_canvas.yview_moveto(0)  # type: ignore[attr-defined]

        def on_category_selected(_event: Any = None) -> None:
            selected = category_list.selection()
            show_category(selected[0] if selected else "basic")

        category_list.bind("<<TreeviewSelect>>", on_category_selected)
        category_list.selection_set("basic")
        show_category("basic")
        self.setting_vars: dict[str, StringVar] = {}
        rows = {category_id: 0 for category_id, _title in categories}
        media_body = pages["media"]._settings_body
        ttk.Label(media_body, text="成片样式", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 10))
        ttk.Label(media_body, text="默认沿用参考封面的双行黄白字与底部字幕。\n日常使用无需调整字号、边距或阴影。", style="AccountMuted.TLabel", justify="left").grid(row=1, column=0, columnspan=3, sticky="w", pady=(0, 16))
        self.media_details_var = BooleanVar(value=False)
        media_details = ttk.Frame(media_body, style="Surface.TFrame")
        media_details.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(12, 0))
        ttk.Checkbutton(media_body, text="自定义字体与排版", variable=self.media_details_var, command=lambda: media_details.grid() if self.media_details_var.get() else media_details.grid_remove()).grid(row=2, column=0, sticky="w")
        self._media_details = media_details

        def page_body(category: str) -> ttk.Frame:
            return media_details if category == "media" else pages[category]._settings_body  # type: ignore[attr-defined]

        def add_entry(category: str, key: str, label: str, width: int = 62, show: str | None = None) -> None:
            body = page_body(category)
            row = rows[category]
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=5)
            variable = StringVar()
            self.setting_vars[key] = variable
            entry = ttk.Entry(body, textvariable=variable, width=width, show=show or "")
            entry.grid(row=row, column=1, sticky="ew", padx=(14, 6), pady=5)
            if show:
                entry.bind("<FocusIn>", lambda event: event.widget.configure(show=""))
                entry.bind("<FocusOut>", lambda event: event.widget.configure(show="*"))
            rows[category] += 1

        def add_directory(category: str, key: str, label: str, title: str) -> None:
            body = page_body(category)
            row = rows[category]
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=5)
            variable = StringVar()
            self.setting_vars[key] = variable
            controls = ttk.Frame(body)
            controls.grid(row=row, column=1, columnspan=2, sticky="ew", padx=(14, 6), pady=5)
            ttk.Button(controls, bootstyle="secondary-outline", text="选择…", command=lambda selected=key, caption=title: self._choose_storage_directory(selected, caption)).pack(side=RIGHT, padx=(8, 0))
            ttk.Entry(controls, textvariable=variable, width=24, state="readonly").pack(side=LEFT, fill=X, expand=True)
            rows[category] += 1

        def add_color_entry(category: str, key: str, label: str) -> None:
            body = page_body(category)
            row = rows[category]
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=5)
            variable = StringVar()
            self.setting_vars[key] = variable
            controls = ttk.Frame(body)
            controls.grid(row=row, column=1, sticky="w", padx=(12, 6), pady=5)
            ttk.Entry(controls, textvariable=variable, width=12).pack(side=LEFT)
            swatch = ttk.Label(controls, text="■", width=3, anchor="center")
            swatch.pack(side=LEFT, padx=(6, 2))
            ttk.Button(controls, bootstyle="secondary-outline", text="选择颜色", command=lambda selected=key, caption=label: self._pick_render_color(selected, caption)).pack(side=LEFT)

            def update_swatch(*_args: Any) -> None:
                swatch.configure(foreground=core.normalize_hex_color(variable.get(), "#808080"))

            variable.trace_add("write", update_swatch)
            update_swatch()
            rows[category] += 1

        def add_section(category: str, title: str, description: str = "") -> None:
            body = page_body(category)
            row = rows[category]
            if row:
                ttk.Separator(body).grid(row=row, column=0, columnspan=3, sticky="ew", pady=(6, 6) if category == "ai" else (16, 14))
                row += 1
            ttk.Label(body, text=title, style="Section.TLabel").grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 3))
            row += 1
            if description:
                ttk.Label(body, text=description, style="Muted.TLabel", wraplength=780, justify="left").grid(row=row, column=0, columnspan=3, sticky="w", pady=(0, 6) if category == "ai" else (0, 10))
                row += 1
            rows[category] = row

        def add_check(category: str, text: str, variable: BooleanVar) -> None:
            body = page_body(category)
            row = rows[category]
            ttk.Checkbutton(body, text=text, variable=variable, bootstyle=f"primary-round-toggle @{SURFACE}").grid(row=row, column=0, columnspan=3, sticky="w", pady=5)
            rows[category] += 1

        for body in (page_body(category_id) for category_id, _title in categories):
            body.columnconfigure(1, weight=1)

        add_section("basic", "基础与自动化", "日常使用只需选择文件位置并打开自动处理；其余参数使用内置策略。")
        add_section("basic", "文件保存位置")
        add_directory("basic", "recordings_dir", "录播保存目录", "选择录播保存目录")
        add_directory("basic", "clips_dir", "切片保存目录", "选择切片保存目录")
        add_section("basic", "自动处理")
        self.auto_slice_var = BooleanVar(value=self.settings.auto_slice)
        add_check("basic", "录播结束后自动转写、总结、生成高光切片并投稿", self.auto_slice_var)
        tab = page_body("basic")
        row = rows["basic"]
        ttk.Label(tab, text="投稿可见性").grid(row=row, column=0, sticky="w", pady=5)
        self.publish_visibility_var = StringVar(value=core.PUBLISH_VISIBILITIES.get(self.settings.publish_visibility, core.PUBLISH_VISIBILITIES["self"]))
        ttk.Combobox(tab, textvariable=self.publish_visibility_var, values=list(core.PUBLISH_VISIBILITIES.values()), state="readonly", width=26).grid(row=row, column=1, sticky="w", padx=(14, 6), pady=5)
        rows["basic"] += 1
        ttk.Label(tab, text="风险标记仍会阻止明显不适合发布的内容。", style="Muted.TLabel").grid(row=rows["basic"], column=1, columnspan=2, sticky="w", padx=(14, 6), pady=(0, 5))
        rows["basic"] += 1

        add_section("media", "字幕与封面", "参考方案的封面使用等线粗体小标题、微软雅黑粗体大标题；字幕使用微软雅黑粗体。自定义字体仍可统一替换。")
        tab = page_body("media")
        row = rows["media"]
        ttk.Label(tab, text="字体方案 / 字体名称").grid(row=row, column=0, sticky="w", pady=5)
        self.setting_vars["render_font_name"] = StringVar()
        try:
            installed_fonts = [core.REFERENCE_FONT_PRESET] + sorted(set(tkfont.families(self.root)) | {"Microsoft YaHei"}, key=str.casefold)
        except Exception:
            installed_fonts = [core.REFERENCE_FONT_PRESET, "Microsoft YaHei"]
        ttk.Combobox(tab, textvariable=self.setting_vars["render_font_name"], values=installed_fonts, width=45).grid(row=row, column=1, sticky="ew", padx=(14, 6), pady=5)
        font_buttons = ttk.Frame(tab)
        font_buttons.grid(row=row, column=2, sticky="w", pady=5)
        ttk.Button(font_buttons, bootstyle="secondary-outline", text="导入字体", command=self._choose_render_font).pack(side=LEFT)
        ttk.Button(font_buttons, bootstyle="secondary-outline", text="使用系统字体", command=self._use_system_render_font).pack(side=LEFT, padx=(6, 0))
        rows["media"] += 1
        row = rows["media"]
        ttk.Label(tab, text="导入字体文件").grid(row=row, column=0, sticky="w", pady=5)
        self.setting_vars["render_font_path"] = StringVar()
        ttk.Entry(tab, textvariable=self.setting_vars["render_font_path"], width=62, state="readonly").grid(row=row, column=1, sticky="ew", padx=(14, 6), pady=5)
        rows["media"] += 1
        self.subtitle_burn_var = BooleanVar(value=self.settings.subtitle_burn_enabled)
        add_check("media", "自动生成切片字幕并硬压到视频画面", self.subtitle_burn_var)
        add_entry("media", "subtitle_font_size", "字幕字号（720p，12-240）", 12)
        add_color_entry("media", "subtitle_color", "字幕文字颜色")
        add_color_entry("media", "subtitle_outline_color", "字幕描边颜色")
        add_entry("media", "subtitle_outline_width", "字幕描边宽度（0-30）", 12)
        tab = page_body("media")
        row = rows["media"]
        ttk.Label(tab, text="字幕位置").grid(row=row, column=0, sticky="w", pady=5)
        self.subtitle_alignment_var = StringVar(value=core.SUBTITLE_ALIGNMENTS.get(self.settings.subtitle_alignment, "底部居中"))
        ttk.Combobox(tab, textvariable=self.subtitle_alignment_var, values=list(core.SUBTITLE_ALIGNMENTS.values()), width=20, state="readonly").grid(row=row, column=1, sticky="w", padx=(14, 6), pady=5)
        rows["media"] += 1
        add_entry("media", "subtitle_margin_v", "字幕垂直边距（0-1250）", 12)
        add_entry("media", "subtitle_margin_l", "字幕左边距（0-1250）", 12)
        add_entry("media", "subtitle_margin_r", "字幕右边距（0-1250）", 12)
        self.cover_text_var = BooleanVar(value=self.settings.cover_text_enabled)
        add_check("media", "在 1280×720 封面上绘制短文案（最多两行）", self.cover_text_var)
        add_entry("media", "cover_font_size", "封面主标题字号（24-180）", 12)
        add_color_entry("media", "cover_primary_color", "封面主色")
        add_color_entry("media", "cover_accent_color", "封面强调色")
        add_color_entry("media", "cover_outline_color", "封面描边颜色")
        add_entry("media", "cover_outline_width", "封面描边宽度（0-20）", 12)
        add_entry("media", "cover_shadow_x", "封面水平阴影（-20 至 20）", 12)
        add_entry("media", "cover_shadow_y", "封面垂直阴影（-20 至 20）", 12)
        tab = page_body("media")
        row = rows["media"]
        ttk.Label(tab, text="封面文字位置").grid(row=row, column=0, sticky="w", pady=5)
        self.cover_position_var = StringVar(value=core.COVER_POSITIONS.get(self.settings.cover_position, core.COVER_POSITIONS["reference"]))
        ttk.Combobox(tab, textvariable=self.cover_position_var, values=list(core.COVER_POSITIONS.values()), width=20, state="readonly").grid(row=row, column=1, sticky="w", padx=(14, 6), pady=5)
        rows["media"] += 1

        add_section("ai", "语音识别（ASR）", "默认使用阿里云，填写 Key 即可，其他参数自动配置。")
        add_entry("ai", "dashscope_api_key", "阿里云 ASR Key", 42, "*")
        add_section("ai", "AI 大模型", "填写 API 地址（到 /v1）和 Key，连接后选择模型，用于总结和生成切片文案。")
        add_entry("ai", "llm_endpoint", "AI API 地址", 42)
        add_entry("ai", "llm_api_key", "AI API Key", 42, "*")
        tab = page_body("ai")
        tab.configure(padding=(22, 12, 28, 8))
        row = rows["ai"]
        ttk.Label(tab, text="AI 模型").grid(row=row, column=0, sticky="w", pady=5)
        self.setting_vars["llm_model"] = StringVar()
        model_controls = ttk.Frame(tab, style="Surface.TFrame")
        model_controls.grid(row=row, column=1, sticky="ew", padx=(14, 6), pady=5)
        self.llm_model_combo = ttk.Combobox(model_controls, textvariable=self.setting_vars["llm_model"], width=24, state="disabled")
        self.llm_model_combo.pack(side=LEFT, fill=X, expand=True)
        self.llm_models_button = ttk.Button(model_controls, text="连接并获取模型", bootstyle="primary", command=self._fetch_llm_models)
        self.llm_models_button.pack(side=RIGHT, padx=(10, 0))
        self.llm_models_status_var = StringVar(value="填好地址和 Key 后，点击「连接并获取模型」。")
        self.llm_models_status_label = ttk.Label(tab, textvariable=self.llm_models_status_var, style="Muted.TLabel", wraplength=580, justify="left")
        self.llm_models_status_label.grid(row=row + 1, column=1, sticky="w", padx=(14, 6), pady=(4, 8))
        self._llm_model_request_id = 0
        self._llm_models_loading = False
        self._llm_models_verified = False
        rows["ai"] += 2

        add_section("advanced", "术语管理", "管理全局与主播词表、主播知识库和 AI 发现的候选。")
        ttk.Button(page_body("advanced"), bootstyle="secondary-outline", text="管理术语与候选", command=self._manage_glossary).grid(row=rows["advanced"], column=0, columnspan=3, sticky="w", pady=5)
        rows["advanced"] += 1
        add_section("advanced", "联网查词", "AI 生成回顾、发现术语和复核候选时可搜索核实。填写任一搜索 Key；也可使用 BRAVE_API_KEY / TAVILY_API_KEY 环境变量。")
        self.mcp_enabled_var = BooleanVar(value=self.settings.mcp_enabled)
        add_check("advanced", "启用联网查词", self.mcp_enabled_var)
        add_entry("advanced", "brave_api_key", "Brave Search Key", 42, "*")
        add_entry("advanced", "tavily_api_key", "Tavily Search Key", 42, "*")
        add_entry("advanced", "mcp_max_tool_rounds", "最多搜索轮次（1-20）", 12)
        add_section("advanced", "媒体工具", "默认使用软件 tools 文件夹中的完整工具；也可指定已安装的版本。")
        for tool_key, tool_label in (("ffmpeg_path", "FFmpeg"), ("ffprobe_path", "FFprobe")):
            add_entry("advanced", tool_key, tool_label, 42)
            ttk.Button(page_body("advanced"), bootstyle="secondary-outline", text="选择…", command=lambda key=tool_key: self._choose_media_tool(key)).grid(row=rows["advanced"] - 1, column=2, padx=(4, 0))
        ttk.Button(page_body("advanced"), bootstyle="secondary-outline", text="检查媒体工具", command=self._check_media_tools).grid(row=rows["advanced"], column=1, sticky="w", padx=14, pady=6)
        media_details.grid_remove()
        footer = ttk.Frame(content, padding=(14, 10, 14, 0), style="Surface.TFrame")
        footer.pack(fill=X)
        ttk.Button(footer, text="恢复默认", bootstyle="secondary-outline", command=self._reset_settings).pack(side=RIGHT, padx=(8, 0))
        ttk.Button(footer, text="保存设置", bootstyle="primary", command=self._save_settings).pack(side=RIGHT)
        ttk.Label(footer, text="设置保存后立即用于新任务。", style="Muted.TLabel").pack(side=RIGHT, padx=(0, 14))
        self._load_setting_vars()
        for key in ("llm_endpoint", "llm_api_key"):
            self.setting_vars[key].trace_add("write", self._invalidate_llm_models)

    def _choose_media_tool(self, key: str) -> None:
        selected = filedialog.askopenfilename(title="选择 " + key.removesuffix("_path"), filetypes=[("可执行文件", "*.exe"), ("所有文件", "*")], parent=self.root)
        if selected:
            self.setting_vars[key].set(selected)

    def _check_media_tools(self) -> None:
        settings = replace(self.settings, ffmpeg_path=self.setting_vars["ffmpeg_path"].get().strip(), ffprobe_path=self.setting_vars["ffprobe_path"].get().strip())
        def check() -> None:
            try:
                core.FFmpeg(settings).ensure_tools()
                self.events.put({"kind": "media_tools", "message": "媒体工具检查通过", "ffmpeg": settings.ffmpeg_path, "ffprobe": settings.ffprobe_path})
            except Exception as exc:
                self.events.put({"kind": "warning", "message": str(exc)})
        self.status_var.set("正在检查媒体工具…")
        self.service.executor.submit(check)

    def _choose_render_font(self) -> None:
        selected = filedialog.askopenfilename(
            parent=self.root,
            title="选择字幕与封面字体",
            filetypes=[("字体文件", "*.ttf *.otf *.ttc *.otc"), ("所有文件", "*.*")],
        )
        if not selected:
            return
        source = Path(selected)
        if source.suffix.lower() not in core.FONT_FILE_SUFFIXES or not source.is_file():
            messagebox.showerror("字体错误", "请选择有效的 TTF、OTF、TTC 或 OTC 字体文件。", parent=self.root)
            return
        family = core.font_family_name(source)
        if not family:
            messagebox.showerror("字体错误", "无法读取字体内部的家族名称，文件可能损坏或格式不受支持。", parent=self.root)
            return
        try:
            with source.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()[:10]
            fonts_dir = self.settings.data_path / "fonts"
            destination = fonts_dir / f"{core.render_filename(source.stem, 64)}-{digest}{source.suffix.lower()}"
            if not destination.exists():
                with core.atomic_output(destination) as temporary:
                    shutil.copy2(source, temporary)
            self.setting_vars["render_font_name"].set(family)
            self.setting_vars["render_font_path"].set(destination.relative_to(self.settings.data_path).as_posix())
            self.status_var.set(f"已导入字体：{family}（保存设置后生效）")
        except (OSError, ValueError) as exc:
            messagebox.showerror("字体错误", f"复制字体失败：{exc}", parent=self.root)

    def _choose_storage_directory(self, key: str, title: str) -> None:
        variable = self.setting_vars.get(key)
        if variable is None:
            return
        current = Path(variable.get()).expanduser()
        initialdir = str(current if current.is_dir() else current.parent if current.parent.is_dir() else Path.cwd())
        selected = filedialog.askdirectory(parent=self.root, title=title, initialdir=initialdir, mustexist=False)
        if selected:
            variable.set(str(Path(selected).expanduser().resolve()))
            self.status_var.set(f"已选择{title.replace('选择', '')}：保存设置后生效")

    def _use_system_render_font(self) -> None:
        self.setting_vars["render_font_path"].set("")
        self.status_var.set("已切换为系统字体（保存设置后生效）")

    def _pick_render_color(self, key: str, title: str) -> None:
        variable = self.setting_vars.get(key)
        if variable is None:
            return
        initial = core.normalize_hex_color(variable.get(), "#FFFFFF")
        _rgb, selected = colorchooser.askcolor(color=initial, title=title, parent=self.root)
        if selected:
            variable.set(selected.upper())

    def _invalidate_llm_models(self, *_args: Any) -> None:
        self._llm_model_request_id += 1
        self._llm_models_verified = False
        self.setting_vars["llm_model"].set("")
        self.llm_model_combo.configure(values=(), state="disabled")
        self.llm_models_status_var.set("请连接并获取当前接口的模型。")
        self.llm_models_status_label.configure(foreground=MUTED)

    def _fetch_llm_models(self) -> None:
        if self._llm_models_loading:
            return
        snapshot = replace(
            self.settings, llm_provider="openai",
            llm_endpoint=self.setting_vars["llm_endpoint"].get().strip(),
            llm_api_key=self.setting_vars["llm_api_key"].get().strip(),
        )
        self._llm_model_request_id += 1
        request_id = self._llm_model_request_id
        self._llm_models_loading = True
        self.llm_models_button.configure(state="disabled", text="连接中…")
        self.llm_model_combo.configure(state="disabled")
        self.llm_models_status_var.set("正在连接 AI 接口并获取模型…")
        self.llm_models_status_label.configure(foreground=MUTED)

        def fetch() -> None:
            event: dict[str, Any] = {"kind": "llm_models", "request_id": request_id}
            try:
                event["models"] = core.LLMClient(snapshot).list_models()
            except Exception as exc:
                event["error"] = core._redact_secret(exc, snapshot.llm_api_key)
            # Workers only touch the queue; Tk is updated by the main thread.
            self.events.put(event)

        threading.Thread(target=fetch, name="llm-model-discovery", daemon=True).start()

    def _handle_llm_models(self, event: dict[str, Any]) -> None:
        if getattr(self, "_closing", False):
            return
        self._llm_models_loading = False
        self.llm_models_button.configure(state="normal", text="连接并获取模型")
        if event["request_id"] != self._llm_model_request_id:
            return
        if event.get("error"):
            self.llm_model_combo.configure(state="readonly" if self.llm_model_combo["values"] else "disabled")
            self.llm_models_status_var.set(str(event["error"]))
            self.llm_models_status_label.configure(foreground=UI_COLORS["danger"])
            return
        models = event["models"]
        self.llm_model_combo.configure(values=models, state="readonly")
        if self.setting_vars["llm_model"].get() not in models:
            self.setting_vars["llm_model"].set(models[0] if len(models) == 1 else "")
        self._llm_models_verified = True
        self.llm_models_status_var.set(f"连接成功，已获取 {len(models)} 个模型。选择模型后保存设置即可。")
        self.llm_models_status_label.configure(foreground=UI_COLORS["success"])

    def _load_setting_vars(self) -> None:
        for key, variable in self.setting_vars.items():
            value = getattr(self.settings, key)
            variable.set(str(value))
        self.mcp_enabled_var.set(self.settings.mcp_enabled)
        self.publish_visibility_var.set(core.PUBLISH_VISIBILITIES.get(self.settings.publish_visibility, core.PUBLISH_VISIBILITIES["self"]))
        model = self.settings.llm_model.strip()
        self.llm_model_combo.configure(values=(model,) if model else (), state="readonly" if model else "disabled")
        if model:
            self.llm_models_status_var.set("已加载保存的模型，可点击「连接并获取模型」刷新列表。")

    def _save_settings(self) -> None:
        settings = replace(self.settings)
        def required_color(key: str, label: str) -> str:
            color = core.normalize_hex_color(self.setting_vars[key].get(), "")
            if not color:
                raise ValueError(f"{label}必须是 #RRGGBB 格式")
            return color

        try:
            llm_endpoint = self.setting_vars["llm_endpoint"].get().strip()
            llm_api_key = self.setting_vars["llm_api_key"].get().strip()
            llm_model = self.setting_vars["llm_model"].get().strip()
            if self._llm_models_loading:
                raise ValueError("正在获取模型，请等待连接完成后保存。")
            if llm_api_key and (not llm_model or llm_model not in self.llm_model_combo["values"]):
                raise ValueError("请先连接 AI 接口，并从列表选择一个模型。")
            if llm_endpoint and (settings.llm_provider == "openai" or self._llm_models_verified):
                llm_endpoint = core.normalize_llm_endpoint(llm_endpoint)

            def storage_directory(key: str, label: str, fallback_name: str) -> str:
                selected = core._resolve_storage_dir(settings.base_dir, self.setting_vars[key].get(), fallback_name)
                try:
                    selected.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise ValueError(f"{label}不可用：{exc}") from exc
                if not selected.is_dir():
                    raise ValueError(f"{label}不是文件夹")
                return str(selected)

            rounds = int(self.setting_vars["mcp_max_tool_rounds"].get().strip() or "5")
            if not 1 <= rounds <= 20:
                raise ValueError("搜索轮次应在 1—20 之间。")
            search_keys = {key: self.setting_vars[key].get().strip() for key in ("brave_api_key", "tavily_api_key")}
            if any(any(char.isspace() or ord(char) < 32 for char in value) for value in search_keys.values()):
                raise ValueError("搜索 API Key 不能包含空白或控制字符。")
            settings.recordings_dir = storage_directory("recordings_dir", "录播保存目录", "recordings")
            settings.clips_dir = storage_directory("clips_dir", "切片保存目录", "clips")
            settings.publish_visibility = core.normalize_publish_visibility(
                {label: value for value, label in core.PUBLISH_VISIBILITIES.items()}.get(self.publish_visibility_var.get(), self.publish_visibility_var.get()),
            )
            font_name = core.normalize_font_name(self.setting_vars["render_font_name"].get(), "")
            if not font_name:
                raise ValueError("字体名称为空或包含逗号、分号、引号、反斜杠等无效字符")
            font_path_text = self.setting_vars["render_font_path"].get().strip()
            if font_path_text:
                font_path = Path(os.path.expandvars(font_path_text)).expanduser()
                if not font_path.is_absolute():
                    font_path = settings.data_path / font_path
                if not font_path.is_file() or font_path.suffix.lower() not in core.FONT_FILE_SUFFIXES:
                    raise ValueError("导入字体文件不存在或格式不受支持")
                imported_family = core.font_family_name(font_path)
                if not imported_family:
                    raise ValueError("无法读取导入字体的家族名称")
                font_name = imported_family
                self.setting_vars["render_font_name"].set(font_name)
            settings.render_font_name = font_name
            settings.render_font_path = font_path_text
            settings.subtitle_burn_enabled = bool(self.subtitle_burn_var.get())
            settings.subtitle_font_size = max(12, min(240, int(self.setting_vars["subtitle_font_size"].get().strip() or "66")))
            settings.subtitle_color = required_color("subtitle_color", "字幕文字颜色")
            settings.subtitle_outline_color = required_color("subtitle_outline_color", "字幕描边颜色")
            settings.subtitle_outline_width = max(0, min(30, int(self.setting_vars["subtitle_outline_width"].get().strip() or "6")))
            subtitle_alignment = {label: value for value, label in core.SUBTITLE_ALIGNMENTS.items()}.get(self.subtitle_alignment_var.get())
            if subtitle_alignment is None:
                raise ValueError("字幕位置无效")
            settings.subtitle_alignment = subtitle_alignment
            settings.subtitle_margin_v = max(0, min(1250, int(self.setting_vars["subtitle_margin_v"].get().strip() or "24")))
            settings.subtitle_margin_l = max(0, min(1250, int(self.setting_vars["subtitle_margin_l"].get().strip() or "30")))
            settings.subtitle_margin_r = max(0, min(1250, int(self.setting_vars["subtitle_margin_r"].get().strip() or "30")))
            settings.cover_text_enabled = bool(self.cover_text_var.get())
            settings.cover_font_size = max(24, min(180, int(self.setting_vars["cover_font_size"].get().strip() or "103")))
            settings.cover_primary_color = required_color("cover_primary_color", "封面主色")
            settings.cover_accent_color = required_color("cover_accent_color", "封面强调色")
            settings.cover_outline_color = required_color("cover_outline_color", "封面描边颜色")
            settings.cover_outline_width = max(0, min(20, int(self.setting_vars["cover_outline_width"].get().strip() or "10")))
            settings.cover_shadow_x = max(-20, min(20, int(self.setting_vars["cover_shadow_x"].get().strip() or "6")))
            settings.cover_shadow_y = max(-20, min(20, int(self.setting_vars["cover_shadow_y"].get().strip() or "10")))
            cover_position = {label: value for value, label in core.COVER_POSITIONS.items()}.get(self.cover_position_var.get())
            if cover_position is None:
                raise ValueError("封面文字位置无效")
            settings.cover_position = cover_position
            # ASR is deliberately fixed to DashScope in the desktop UI.  The
            # old provider selector was the source of accidental local-
            # Whisper runs after a cloud error.
            settings.transcription_provider = "dashscope"
            settings.dashscope_api_key = self.setting_vars["dashscope_api_key"].get().strip()
            # Hidden ASR/tuning fields keep their defaults or existing values.
            # A discovered model uses the same compatible API for actual chat.
            if self._llm_models_verified:
                settings.llm_provider = "openai"
            settings.llm_endpoint = llm_endpoint
            settings.llm_model = llm_model
            settings.llm_api_key = llm_api_key
            settings.mcp_enabled = bool(self.mcp_enabled_var.get())
            settings.mcp_max_tool_rounds = rounds
            for key, value in search_keys.items():
                setattr(settings, key, value)
            settings.auto_slice = bool(self.auto_slice_var.get())
            settings.ffmpeg_path = self.setting_vars["ffmpeg_path"].get().strip() or "ffmpeg"
            settings.ffprobe_path = self.setting_vars["ffprobe_path"].get().strip() or "ffprobe"
            settings.save(self.settings_path)
            for field in fields(core.Settings):
                setattr(self.settings, field.name, getattr(settings, field.name))
            self.status_var.set("设置已保存")
            self._append_log("设置已保存")
        except ValueError as exc:
            messagebox.showerror("设置错误", f"设置值无效：{exc}", parent=self.root)

    def _reset_settings(self) -> None:
        """Restore safe defaults without touching recordings or the database."""
        if not messagebox.askyesno("恢复默认设置", "仅恢复设置项，不会删除录播、切片或任务。继续？", parent=self.root):
            return
        defaults = core.Settings(base_dir=self.settings.base_dir)
        for key, variable in self.setting_vars.items():
            if hasattr(defaults, key):
                variable.set(str(getattr(defaults, key)))
        self.auto_slice_var.set(defaults.auto_slice)
        self.publish_visibility_var.set(core.PUBLISH_VISIBILITIES[defaults.publish_visibility])
        self.subtitle_burn_var.set(defaults.subtitle_burn_enabled)
        self.cover_text_var.set(defaults.cover_text_enabled)
        self.mcp_enabled_var.set(defaults.mcp_enabled)
        self.subtitle_alignment_var.set(core.SUBTITLE_ALIGNMENTS[defaults.subtitle_alignment])
        self.cover_position_var.set(core.COVER_POSITIONS[defaults.cover_position])
        self._invalidate_llm_models()
        self.status_var.set("已恢复安全默认值，点击保存设置生效")

    def _selected_iid(self, tree: ttk.Treeview) -> str | None:
        selected = tree.selection()
        return selected[0] if selected else None

    def _add_room(self) -> None:
        room_id = simpledialog.askstring("添加直播间", "输入 Bilibili 房间号：", parent=self.root)
        if room_id is None:
            return
        room_id = room_id.strip()
        url_match = re.search(r"live\.bilibili\.com/([0-9]+)", room_id, re.IGNORECASE)
        if url_match:
            room_id = url_match.group(1)
        if not re.fullmatch(r"\d+", room_id):
            messagebox.showerror("房间号无效", "房间号只能包含数字。", parent=self.root)
            return
        name = simpledialog.askstring("添加直播间", "给这个房间起一个名称（可留空）：", parent=self.root) or room_id
        try:
            self.db.add_room(room_id, name)
            self._refresh_rooms()
            self._append_log(f"已添加直播间 {room_id}")
        except Exception as exc:
            messagebox.showerror("添加失败", str(exc), parent=self.root)

    def _edit_room(self) -> None:
        room_id = self._selected_iid(self.room_tree)
        room = self.db.get_room(room_id) if room_id else None
        if not room:
            messagebox.showinfo("主播配置", "请先选择直播间。", parent=self.root)
            return
        existing = getattr(self, "_room_editor", None)
        if existing and existing.winfo_exists():
            existing.lift()
            return
        window = Toplevel(self.root)
        self._room_editor = window
        window.title("主播配置")
        window.geometry("660x590")
        window.minsize(600, 560)
        window.transient(self.root)
        body = ttk.Frame(window, padding=22)
        body.pack(fill=BOTH, expand=True)
        body.columnconfigure(1, weight=1)
        ttk.Label(body, text="主播配置", style="Section.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 15))
        variables = {}
        for row, (key, label) in enumerate((("name", "显示名称"), ("uid", "主播 UID"), ("replay_source", "回放来源（可选）"), ("llm_model", "专用模型（可选）")), 1):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", pady=7)
            variables[key] = StringVar(value=str(room.get(key) or ""))
            ttk.Entry(body, textvariable=variables[key]).grid(row=row, column=1, sticky="ew", padx=(14, 0), pady=7)
        accounts = {"使用全局录制账号": 0}
        for account in self.db.list_cookie_accounts():
            if account.get("enabled") and account.get("role") in {"both", "download"}:
                accounts[f"{account['name']} · {account['id']}"] = int(account["id"])
        selected = next((label for label, value in accounts.items() if value == int(room.get("account_id") or 0)), "使用全局录制账号")
        variables["account"] = StringVar(value=selected)
        ttk.Label(body, text="录制与下载账号").grid(row=5, column=0, sticky="w", pady=7)
        ttk.Combobox(body, values=list(accounts), textvariable=variables["account"], state="readonly").grid(row=5, column=1, sticky="ew", padx=(14, 0), pady=7)
        controls = ttk.Frame(body)
        controls.grid(row=6, column=0, columnspan=2, sticky="ew", pady=14)
        for key, label in (("auto_record", "自动录制"), ("auto_asr", "转写与回顾"), ("auto_slice", "生成切片")):
            variables[key] = BooleanVar(value=bool(room.get(key, 1)))
            ttk.Checkbutton(controls, text=label, variable=variables[key]).pack(side=LEFT, padx=(0, 18))
        ttk.Label(body, text="回顾模板（可选，留空使用默认）").grid(row=7, column=0, columnspan=2, sticky="w", pady=(0, 6))
        template = Text(body, height=4, wrap="word", font=("Microsoft YaHei UI", 10))
        template.grid(row=8, column=0, columnspan=2, sticky="nsew")
        template.insert("1.0", str(room.get("recap_template") or ""))
        body.rowconfigure(8, weight=1)
        message = StringVar()
        ttk.Label(body, textvariable=message, wraplength=570, foreground=UI_COLORS["danger"]).grid(row=9, column=0, columnspan=2, sticky="w", pady=8)
        def save() -> None:
            uid = variables["uid"].get().strip()
            if uid and not uid.isdigit():
                message.set("主播 UID 应为数字；不确定时可先留空。")
                return
            try:
                self.db.update_room_config(room_id, name=variables["name"].get().strip() or room_id, uid=uid, replay_source=variables["replay_source"].get().strip(), llm_model=variables["llm_model"].get().strip(), recap_template=template.get("1.0", END).strip(), account_id=accounts[variables["account"].get()], **{key: int(variables[key].get()) for key in ("auto_record", "auto_asr", "auto_slice")})
            except (OSError, sqlite3.Error, ValueError) as exc:
                message.set(str(exc))
                return
            self._refresh_rooms()
            window.destroy()
        footer = ttk.Frame(body)
        footer.grid(row=10, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(footer, text="保存主播配置", command=save, bootstyle="primary").pack(side=RIGHT)
        ttk.Button(footer, bootstyle="secondary-outline", text="取消", command=window.destroy).pack(side=RIGHT, padx=8)
        window.bind("<Escape>", lambda _event: window.destroy())
        self._room_editor_vars = variables

    def _save_account_defaults(self, **changes: Any) -> None:
        settings = replace(self.settings, **changes)
        account = self.db.get_cookie_account(settings.publish_account_id) if settings.publish_account_id else None
        settings.uploader_uid = core.parse_cookie(account["cookie"]).get("DedeUserID", "") if account else ""
        settings.save(self.settings_path)
        self.settings.__dict__.update(settings.__dict__)

    def _select_account(self, role: str) -> None:
        account_id = self.account_choices.get(role, {}).get(self.account_choice_vars[role].get())
        if account_id is None:
            return
        try:
            self._save_account_defaults(**{f"{role}_account_id": account_id})
            self.status_var.set("账号选择已保存")
        except OSError:
            messagebox.showerror("账号设置未保存", "无法写入设置，请检查数据目录权限后重试。", parent=self.root)
        self._accounts_signature = None
        self._refresh_accounts()

    def _refresh_accounts(self) -> None:
        accounts = self.db.list_cookie_accounts()
        signature = ([(item["id"], item["name"], item["role"], item["enabled"], item["last_status"], item["updated_at"], item["avatar_png"]) for item in accounts], self.settings.download_account_id, self.settings.publish_account_id)
        if self._accounts_signature == signature:
            return
        self._accounts_signature = signature
        self.account_count_var.set(f"账号  ·  {len(accounts)}")
        for role in ("download", "publish"):
            choices = {f"{item['name']} · UID {core.parse_cookie(item['cookie']).get('DedeUserID', '待更新')}": int(item["id"]) for item in accounts if item["enabled"] and item["role"] in {"both", role}}
            self.account_choices[role] = choices
            selected_id = getattr(self.settings, f"{role}_account_id")
            selected = next((label for label, value in choices.items() if value == selected_id), None)
            self.account_choice_vars[role].set(selected or ("账号不可用，请重新选择" if selected_id else "请选择账号" if choices else "请先扫码登录"))
            for combo_role, combo in self.account_combos:
                if combo_role == role:
                    combo.configure(values=list(choices), state="readonly" if choices else "disabled")
        for widget in self.accounts_body.winfo_children():
            widget.destroy()
        self._account_images.clear()
        if not accounts:
            empty = ttk.Frame(self.accounts_body, padding=(20, 28), style="Surface.TFrame")
            empty.pack(fill=X)
            ttk.Label(empty, text="还没有登录账号", style="AccountTitle.TLabel").pack(pady=(0, 8))
            ttk.Label(empty, text="点击「添加账号」，使用手机扫码即可登录。", style="AccountMuted.TLabel").pack(pady=(0, 16))
            ttk.Button(empty, text="扫码登录", style="AccountAction.TButton", command=self._add_account).pack()
        for item in accounts:
            account_id = int(item["id"])
            row = ttk.Frame(self.accounts_body, padding=(8, 16), style="Surface.TFrame")
            row.pack(fill=X)
            avatar = Canvas(row, width=64, height=64, highlightthickness=0, background=SURFACE)
            avatar.pack(side=LEFT, padx=(0, 16))
            avatar.create_oval(0, 0, 63, 63, fill=UI_COLORS["selectbg"], outline="")
            avatar.create_text(32, 31, text=str(item["name"])[:1], fill=UI_COLORS["primary"], font=("Microsoft YaHei UI", 19))
            if item["avatar_png"]:
                try:
                    with Image.open(io.BytesIO(item["avatar_png"])) as source:
                        picture = source.convert("RGBA").resize((64, 64), Image.Resampling.LANCZOS)
                    mask = Image.new("L", (64, 64))
                    ImageDraw.Draw(mask).ellipse((0, 0, 63, 63), fill=255)
                    picture.putalpha(mask)
                    photo = ImageTk.PhotoImage(picture, master=self.root)
                    self._account_images.append(photo)
                    avatar.create_image(32, 32, image=photo)
                except (OSError, ValueError):
                    pass
            controls = ttk.Frame(row, style="Surface.TFrame")
            controls.pack(side=RIGHT, padx=(12, 0))
            menu = Menu(controls, tearoff=False)
            menu.add_command(label="重新扫码登录", command=lambda value=account_id: self._add_account(value))
            menu.add_command(label="检查登录状态", command=lambda value=account_id: self.service.check_login(value))
            menu.add_separator()
            menu.add_command(label="移除账号", command=lambda value=account_id: self._remove_account(value))
            button = ttk.Menubutton(controls, text="更多", menu=menu, style="AccountMenu.TMenubutton")
            button.pack()
            info = ttk.Frame(row, style="Surface.TFrame")
            info.pack(side=LEFT, fill=X, expand=True)
            heading = ttk.Frame(info, style="Surface.TFrame")
            heading.pack(fill=X)
            ttk.Label(heading, text="哔哩哔哩", style="AccountBadge.TLabel").pack(side=LEFT, padx=(0, 10))
            name = ttk.Label(heading, text=str(item["name"]), style="AccountTitle.TLabel", wraplength=460)
            name.pack(side=LEFT, fill=X, expand=True)
            heading.bind("<Configure>", lambda event, label=name: label.configure(wraplength=max(80, event.width - 110)))
            uid = core.parse_cookie(item["cookie"]).get("DedeUserID", "待重新登录后获取")
            uses = []
            if account_id == self.settings.download_account_id:
                uses.append("录制与下载")
            if account_id == self.settings.publish_account_id:
                uses.append("投稿")
            status = str(item["last_status"] or "已保存，可检查登录状态") if item["enabled"] else "已停用，请重新扫码"
            ttk.Label(info, text=f"UID {uid}  ·  {status}" + (f"  ·  用于{'、'.join(uses)}" if uses else ""), style="AccountMuted.TLabel", wraplength=650).pack(anchor="w", pady=(7, 0))
            ttk.Separator(self.accounts_body).pack(fill=X)
            for widget in (row, avatar, info, heading, name):
                widget.bind("<MouseWheel>", lambda event: self.accounts_canvas.yview_scroll(-int(event.delta / 120), "units"))

    def _remove_account(self, account_id: int) -> None:
        account = self.db.get_cookie_account(account_id)
        if not account or not messagebox.askyesno("移除账号", f"移除「{account['name']}」的本机登录状态？\n再次使用时需要重新扫码登录。", parent=self.root):
            return
        try:
            self.db.remove_cookie_account(account_id)
            changes = {f"{role}_account_id": 0 for role in ("download", "publish") if getattr(self.settings, f"{role}_account_id") == account_id}
            self._save_account_defaults(**changes)
            self.status_var.set("账号已移除")
        except (OSError, sqlite3.Error):
            messagebox.showerror("账号操作未完成", "无法保存账号变更，请检查数据目录权限。", parent=self.root)
        self._refresh_accounts()

    def _add_account(self, account_id: int | None = None) -> None:
        dialog = getattr(self, "_qr_dialog", None)
        if dialog and dialog.winfo_exists():
            dialog.lift()
            return
        try:
            self._qr_previous_focus = self.root.focus_get()
        except KeyError:
            self._qr_previous_focus = self.root  # ttk 原生下拉框没有对应的 Python Widget。
        self._qr_account_id = account_id
        dialog = Toplevel(self.root)
        dialog.withdraw()
        self._qr_dialog = dialog
        dialog.title("重新登录" if account_id else "添加账号")
        dialog.configure(background=SURFACE)
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.protocol("WM_DELETE_WINDOW", self._close_qr_login)
        dialog.bind("<Escape>", lambda _event: self._close_qr_login())
        body = ttk.Frame(dialog, padding=(24, 18), style="Surface.TFrame")
        body.pack(fill=BOTH, expand=True)
        ttk.Label(body, text="重新登录" if account_id else "添加账号", style="AccountTitle.TLabel").pack(anchor="w", pady=(0, 10))
        ttk.Separator(body).pack(fill=X, pady=(0, 14))
        ttk.Label(body, text="平台", style="AccountText.TLabel").pack(anchor="w", pady=(0, 8))
        ttk.Label(body, text="哔哩哔哩", style="AccountPlatform.TLabel", anchor="center").pack(fill=X)
        ttk.Label(body, text="扫码登录", style="AccountText.TLabel", anchor="center").pack(fill=X, pady=(16, 0))
        qr_area = ttk.Frame(body, width=264, height=264, style="Surface.TFrame")
        qr_area.pack(pady=(8, 10))
        qr_area.pack_propagate(False)
        self._qr_image_label = ttk.Label(qr_area, text="正在获取二维码…", style="AccountMuted.TLabel", anchor="center")
        self._qr_image_label.pack(fill=BOTH, expand=True)
        self._qr_status_var = StringVar(value="请稍候…")
        status_area = ttk.Frame(body, height=44, style="Surface.TFrame")
        status_area.pack(fill=X, pady=(0, 12))
        status_area.pack_propagate(False)
        self._qr_status_label = ttk.Label(status_area, textvariable=self._qr_status_var, style="AccountText.TLabel", wraplength=352, anchor="center", justify="center")
        self._qr_status_label.pack(fill=BOTH, expand=True)
        buttons = ttk.Frame(body, style="Surface.TFrame")
        buttons.pack(side="bottom")
        self._qr_refresh_button = ttk.Button(buttons, text="刷新二维码", style="AccountOutline.TButton", command=self._start_qr_login)
        self._qr_refresh_button.pack(side=LEFT, padx=(0, 12))
        cancel_button = ttk.Button(buttons, text="取消", style="AccountCancel.TButton", command=self._close_qr_login)
        cancel_button.pack(side=LEFT)
        dialog.update_idletasks()
        width, height = max(400, body.winfo_reqwidth()), body.winfo_reqheight()
        x = max(0, min(self.root.winfo_rootx() + (self.root.winfo_width() - width) // 2, self.root.winfo_screenwidth() - width))
        y = max(0, min(self.root.winfo_rooty() + (self.root.winfo_height() - height) // 2, self.root.winfo_screenheight() - height - 48))
        dialog.geometry(f"{width}x{height}+{x}+{y}")
        dialog.deiconify()
        dialog.grab_set()
        cancel_button.focus_set()
        self._start_qr_login()

    def _start_qr_login(self) -> None:
        if getattr(self, "_qr_cancel", None):
            self._qr_cancel.set()
        self._qr_request_id = getattr(self, "_qr_request_id", 0) + 1
        self._qr_image = None
        self._qr_image_label.configure(image="", text="正在获取二维码…")
        self._qr_status_var.set("正在连接 Bilibili…")
        self._qr_status_label.configure(foreground=UI_COLORS["fg"])
        self._qr_refresh_button.configure(state="disabled")
        self._qr_cancel = self.service.qr_login_account(self._qr_request_id)

    def _handle_qr_login(self, event: dict[str, Any]) -> None:
        dialog = getattr(self, "_qr_dialog", None)
        if not dialog or not dialog.winfo_exists() or event.get("request_id") != self._qr_request_id or self._qr_cancel.is_set():
            return
        state = event.get("state")
        data = event.get("data") or {}
        self._qr_status_var.set(str(event.get("message") or ""))
        if state == "ready":
            source = data["image"]
            modules = source.width // 6
            pixels = modules * max(1, 256 // modules)
            self._qr_image = ImageTk.PhotoImage(source.resize((pixels, pixels), Image.Resampling.NEAREST), master=dialog)
            self._qr_image_label.configure(image=self._qr_image, text="")
            self._qr_refresh_button.configure(state="normal")
        elif state == "success":
            try:
                account_id = self.db.save_bilibili_account(data["cookie"], data["profile"], data.get("avatar_png", b""), self._qr_account_id)
                account = self.db.get_cookie_account(account_id)
                changes = {f"{role}_account_id": account_id for role in ("download", "publish") if not getattr(self.settings, f"{role}_account_id") and account["role"] in {role, "both"}}
                self._save_account_defaults(**changes)
            except (OSError, sqlite3.Error, ValueError) as exc:
                message = str(exc) if isinstance(exc, ValueError) else "登录信息保存失败，请检查数据目录权限后重新扫码。"
                self._handle_qr_login({"request_id": self._qr_request_id, "state": "error", "message": message})
            else:
                self._close_qr_login()
                self._select_notebook_tab("账号")
                self.status_var.set(f"登录成功：{account['name']}")
                self._append_log(f"Bilibili 账号已登录：{account['name']}")
            self._accounts_signature = None
            self._refresh_accounts()
        elif state == "error":
            self._qr_image = None
            self._qr_image_label.configure(image="", text="请刷新二维码")
            self._qr_status_label.configure(foreground=UI_COLORS["danger"])
            self._qr_refresh_button.configure(state="normal")

    def _close_qr_login(self) -> None:
        if getattr(self, "_qr_cancel", None):
            self._qr_cancel.set()
        dialog = getattr(self, "_qr_dialog", None)
        if dialog and dialog.winfo_exists():
            dialog.grab_release()
            dialog.destroy()
        self._qr_dialog = None
        self._qr_image = None
        focus = getattr(self, "_qr_previous_focus", None)
        if focus and focus.winfo_exists():
            focus.focus_set()

    def _manage_glossary(self, recording_id: int | None = None) -> None:
        existing = getattr(self, "_glossary_window", None)
        if existing and existing.winfo_exists() and not self._glossary_close():
            return
        store = self.db.glossary
        for room in self.db.list_rooms():
            store.channel_for_recording({"room_id": room["room_id"]}, room)
        record = self.db.get_recording(recording_id) if recording_id else None
        channel = store.channel_for_recording(record, self.db.get_room(str(record.get("room_id") or "")) or {}) if record else ""
        window = self._glossary_window = Toplevel(self.root)
        window.title("术语管理与候选审核")
        window.geometry("1080x750")
        window.minsize(880, 640)
        window.transient(self.root)
        body = ttk.Frame(window, padding=16)
        body.pack(fill=BOTH, expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(3, weight=1)
        top = ttk.Frame(body)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        ttk.Label(top, text="术语范围").pack(side=LEFT, padx=(0, 10))
        scope_var = self._glossary_scope_var = StringVar()
        scope_combo = ttk.Combobox(top, textvariable=scope_var, state="readonly", width=40)
        scope_combo.pack(side=LEFT, fill=X, expand=True)
        ttk.Button(top, bootstyle="secondary-outline", text="添加主播", command=lambda: edit_channel()).pack(side=LEFT, padx=(8, 0))
        edit_channel_button = ttk.Button(top, bootstyle="secondary-outline", text="编辑主播", command=lambda: edit_channel(self._glossary_channel))
        edit_channel_button.pack(side=LEFT, padx=(8, 0))
        if record:
            binding = ttk.Frame(body)
            binding.grid(row=1, column=0, sticky="ew", pady=(0, 10))
            ttk.Label(binding, text="当前录播：" + str(record["title"])[:55]).pack(side=LEFT, fill=X, expand=True)
            binding_button = ttk.Button(binding, bootstyle="secondary-outline", text="用于这条录播", command=lambda: bind_record())
            binding_button.pack(side=RIGHT)
        ttk.Label(body, text="启用的词条用于 Fun-ASR 热词和回顾校正；主播词条优先于同名全局词条。", style="Muted.TLabel").grid(row=2, column=0, sticky="w", pady=(0, 10))
        notebook = ttk.Notebook(body)
        notebook.grid(row=3, column=0, sticky="nsew")
        terms_page, notes_page, candidates_page = (ttk.Frame(notebook, padding=12) for _ in range(3))
        for page, label in ((terms_page, "术语表"), (notes_page, "主播知识库"), (candidates_page, "候选审核")):
            notebook.add(page, text=label)
            page.columnconfigure(0, weight=1)
        terms_page.rowconfigure(1, weight=1)
        notes_page.rowconfigure(1, weight=1)
        candidates_page.rowconfigure(2, weight=1)
        status = self._glossary_status_var = StringVar()
        ttk.Label(body, textvariable=status, style="Muted.TLabel", wraplength=980, justify="left").grid(row=4, column=0, sticky="ew", pady=(10, 0))
        state: dict[str, Any] = {"term_id": None, "candidate_id": None, "candidate_baseline": ("", "", ""), "candidate_version": (), "term_baseline": ("", "", "", True), "note_baseline": "", "rows": {}, "candidates": {}, "recordings": {}}
        self._glossary_channel = channel
        choices: dict[str, str] = {}

        term_toolbar = ttk.Frame(terms_page)
        term_toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(term_toolbar, text="搜索").pack(side=LEFT)
        search_var = StringVar()
        ttk.Entry(term_toolbar, name="glossary_search", textvariable=search_var, width=24).pack(side=LEFT, padx=(8, 12))
        ttk.Button(term_toolbar, bootstyle="secondary-outline", text="导入文件", command=lambda: import_terms()).pack(side=RIGHT)
        ttk.Button(term_toolbar, bootstyle="secondary-outline", text="导出 JSON", command=lambda: export_terms()).pack(side=RIGHT, padx=8)
        table_frame = ttk.Frame(terms_page)
        table_frame.grid(row=1, column=0, sticky="nsew")
        columns = ("term", "canonical", "category", "source", "enabled")
        tree = ttk.Treeview(table_frame, columns=columns, show="headings", selectmode="extended", height=8)
        for key, label, width in zip(columns, ("原始写法", "正确写法", "分类", "来源", "状态"), (240, 240, 110, 75, 75), strict=False):
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=50)
        scroll = ttk.Scrollbar(table_frame, command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side=RIGHT, fill=Y)
        tree.pack(fill=BOTH, expand=True)
        editor = ttk.Frame(terms_page)
        editor.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        term_vars = self._glossary_term_vars = {key: StringVar() for key in ("term", "canonical", "category")}
        term_enabled = BooleanVar(value=True)
        for col, (key, label) in enumerate((("term", "原始写法"), ("canonical", "正确写法"), ("category", "分类"))):
            ttk.Label(editor, text=label).grid(row=0, column=col, sticky="w", pady=(0, 4))
            control = ttk.Combobox(editor, textvariable=term_vars[key], values=CATEGORIES, width=12) if key == "category" else ttk.Entry(editor, textvariable=term_vars[key], width=25)
            control.grid(row=1, column=col, sticky="ew", padx=(0, 10))
            editor.columnconfigure(col, weight=1)
        ttk.Checkbutton(editor, text="启用", variable=term_enabled).grid(row=1, column=3, sticky="w")
        term_buttons = ttk.Frame(terms_page)
        term_buttons.grid(row=3, column=0, sticky="ew", pady=(10, 0))
        for label, callback, style in (
            ("保存词条", lambda: save_term(), "primary"),
            ("新建", lambda: new_term(), "secondary"),
            ("启用选中", lambda: change_terms("enable"), "secondary"),
            ("停用选中", lambda: change_terms("disable"), "secondary"),
            ("删除选中", lambda: change_terms("delete"), "danger"),
        ):
            ttk.Button(term_buttons, text=label, command=callback, bootstyle=style).pack(side=LEFT, padx=(0, 8))

        ttk.Label(notes_page, text="填写主播昵称、粉丝称呼、常用梗和写作要求，供 AI 生成回顾时参考。", style="Muted.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 10))
        note_frame = ttk.Frame(notes_page)
        note_frame.grid(row=1, column=0, sticky="nsew")
        note_text = Text(note_frame, name="glossary_note", wrap="word", font=("Microsoft YaHei UI", 10), relief="solid", borderwidth=1, padx=10, pady=8, undo=True)
        note_scroll = ttk.Scrollbar(note_frame, command=note_text.yview)
        note_text.configure(yscrollcommand=note_scroll.set)
        note_scroll.pack(side=RIGHT, fill=Y)
        note_text.pack(fill=BOTH, expand=True)
        ttk.Button(notes_page, text="保存知识库", command=lambda: save_note(), bootstyle="primary").grid(row=2, column=0, sticky="w", pady=(10, 0))

        candidate_toolbar = ttk.Frame(candidates_page)
        candidate_toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(candidate_toolbar, text="状态").pack(side=LEFT)
        statuses = {"待审核": "pending", "已通过": "approved", "已拒绝": "rejected", "全部": "all"}
        candidate_status = StringVar(value="待审核")
        candidate_filter = ttk.Combobox(candidate_toolbar, textvariable=candidate_status, values=list(statuses), state="readonly", width=10)
        candidate_filter.pack(side=LEFT, padx=8)
        review_button = ttk.Button(candidate_toolbar, bootstyle="secondary-outline", text="AI 复核待审", command=lambda: start_job("review"))
        review_button.pack(side=LEFT, padx=(0, 8))
        ttk.Button(candidate_toolbar, bootstyle="secondary-outline", text="刷新", command=lambda: refresh()).pack(side=LEFT)
        source_bar = ttk.Frame(candidates_page)
        source_bar.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(source_bar, text="录播").pack(side=LEFT)
        source_var = StringVar()
        source_combo = ttk.Combobox(source_bar, textvariable=source_var, state="readonly")
        source_combo.pack(side=LEFT, fill=X, expand=True, padx=8)
        discover_button = ttk.Button(source_bar, bootstyle="secondary-outline", text="发现新术语", command=lambda: start_job("discover"))
        discover_button.pack(side=RIGHT)
        candidate_frame = ttk.Frame(candidates_page)
        candidate_frame.grid(row=2, column=0, sticky="nsew")
        candidate_columns = ("term", "canonical", "category", "confidence", "score", "occurrences", "sessions")
        candidate_tree = ttk.Treeview(candidate_frame, columns=candidate_columns, show="headings", selectmode="extended", height=6)
        for key, label, width in zip(candidate_columns, ("原始写法", "建议写法", "分类", "置信度", "综合分", "估计次数", "场次"), (190, 190, 80, 70, 70, 80, 55), strict=False):
            candidate_tree.heading(key, text=label)
            candidate_tree.column(key, width=width, minwidth=45)
        candidate_tree.tag_configure("verified", background="#DEECD6", foreground=UI_COLORS["success"])
        candidate_scroll = ttk.Scrollbar(candidate_frame, command=candidate_tree.yview)
        candidate_tree.configure(yscrollcommand=candidate_scroll.set)
        candidate_scroll.pack(side=RIGHT, fill=Y)
        candidate_tree.pack(fill=BOTH, expand=True)
        details = Text(candidates_page, name="glossary_evidence", height=4, wrap="word", state="disabled", font=("Microsoft YaHei UI", 9), relief="solid", borderwidth=1, padx=8, pady=5)
        details.grid(row=3, column=0, sticky="ew", pady=8)
        candidate_edit = ttk.Frame(candidates_page)
        candidate_edit.grid(row=4, column=0, sticky="ew")
        candidate_vars = {key: StringVar() for key in ("term", "canonical", "category")}
        for col, (key, label) in enumerate((("term", "原始写法"), ("canonical", "通过前修正写法"), ("category", "分类"))):
            ttk.Label(candidate_edit, text=label).grid(row=0, column=col, sticky="w")
            ttk.Entry(candidate_edit, textvariable=candidate_vars[key], width=18).grid(row=1, column=col, sticky="ew", padx=(0, 8), pady=(4, 0))
            candidate_edit.columnconfigure(col, weight=1)
        candidate_buttons = ttk.Frame(candidates_page)
        candidate_buttons.grid(row=5, column=0, sticky="ew", pady=(10, 0))
        ttk.Button(candidate_buttons, text="通过选中", bootstyle="primary", command=lambda: approve_candidates()).pack(side=LEFT)
        ttk.Button(candidate_buttons, bootstyle="secondary-outline", text="拒绝选中", command=lambda: reject_candidates()).pack(side=LEFT, padx=8)
        ttk.Label(candidate_buttons, text="AI 复核后仍需通过；批量通过使用各条建议写法。", style="Muted.TLabel").pack(side=LEFT, padx=4)

        def term_values() -> tuple:
            return (*(term_vars[key].get() for key in ("term", "canonical", "category")), term_enabled.get())

        def may_discard() -> bool:
            dirty = term_values() != state["term_baseline"] or note_text.get("1.0", "end-1c") != state["note_baseline"] or (state["candidate_id"] is not None and tuple(variable.get() for variable in candidate_vars.values()) != state["candidate_baseline"])
            return not dirty or messagebox.askyesno("尚未保存", "词条或备注尚未保存，放弃这些修改？", parent=window)

        def rebuild_choices(selected: str) -> None:
            choices.clear()
            choices["全局术语"] = ""
            choices.update({f"{item['name']} · {item['channel_id']}": item["channel_id"] for item in store.channels()})
            scope_combo.configure(values=list(choices))
            scope_var.set(next((label for label, value in choices.items() if value == selected), "全局术语"))

        def show_scope(_event: Any = None) -> None:
            selected = choices.get(scope_var.get(), "")
            if selected != self._glossary_channel and not may_discard():
                rebuild_choices(self._glossary_channel)
                return
            self._glossary_channel = selected
            new_term(False)
            note_text.delete("1.0", END)
            note_text.insert("1.0", store.note(selected))
            state["note_baseline"] = note_text.get("1.0", "end-1c")
            edit_channel_button.configure(state="normal" if selected else "disabled")
            if record:
                binding_button.configure(text="用于这条录播" if selected else "恢复自动匹配")
            refresh()
            count = len(store.entries(selected))
            status.set(f"当前范围共 {count} 条词条。保存后用于后续识别和回顾。" if count else "还没有词条，可在下方添加或导入 Hikami-Go 的 JSON / Markdown 术语表。")

        def refresh() -> None:
            selected = self._glossary_channel
            rows = {item["term"]: item for item in store.entries("")} if selected else {}
            rows.update({item["term"]: item for item in store.entries(selected)})
            state["rows"] = {str(item["id"]): item for item in sorted(rows.values(), key=lambda item: item["term"]) if not search_var.get() or search_var.get().casefold() in (item["term"] + item["canonical"] + item["category"]).casefold()}
            chosen = tree.selection()
            tree.delete(*tree.get_children())
            for key, item in state["rows"].items():
                tree.insert("", END, iid=key, values=(item["term"], item["canonical"], item["category"], "全局" if not item["channel_id"] else "主播", "启用" if item["enabled"] else "停用"))
            tree.selection_set([key for key in chosen if key in state["rows"]])
            candidates = store.candidates(selected, statuses[candidate_status.get()]) if selected else []
            state["candidates"] = {str(item["id"]): item for item in candidates}
            chosen_candidates = candidate_tree.selection()
            candidate_tree.delete(*candidate_tree.get_children())
            for key, item in state["candidates"].items():
                candidate_tree.insert("", END, iid=key, values=(item["term"], item["canonical"], item["category"], f"{item['confidence']:.0%}", f"{item['score']:.0%}", item["occurrence_count"], item["session_count"]), tags=("verified",) if item["ai_review"] and item["confidence"] > 0.9 else ())
            candidate_tree.selection_set([key for key in chosen_candidates if key in state["candidates"]])
            records = self.db.list_recordings()
            channel_rooms = {ch["room_id"] for ch in store.channels() if ch["channel_id"] == selected and ch["room_id"]}
            selected_records = [item for item in records if selected and (str(item.get("glossary_channel_id") or "") == selected or (not item.get("glossary_channel_id") and item.get("room_id") in channel_rooms))]
            state["recordings"] = {f"#{item['id']} · {item['title']}": item["id"] for item in selected_records}
            source_combo.configure(values=list(state["recordings"]))
            if source_var.get() not in state["recordings"]:
                source_var.set(next((label for label, value in state["recordings"].items() if value == recording_id), next(iter(state["recordings"]), "")))
            with self.service._glossary_jobs_lock:
                busy = any(key[0] == selected for key in self.service._glossary_jobs)
            review_button.configure(state="normal" if selected and store.candidates(selected) and not busy else "disabled")
            discover_button.configure(state="normal" if selected and state["recordings"] and not busy else "disabled")

        def select_term(_event: Any = None) -> None:
            selected = tree.selection()
            if not selected or selected[0] == state["term_id"]:
                return
            if term_values() != state["term_baseline"] and not messagebox.askyesno("尚未保存", "放弃当前词条的修改？", parent=window):
                if state["term_id"] in state["rows"]:
                    tree.selection_set(state["term_id"])
                return
            item = state["rows"][selected[0]]
            state["term_id"] = selected[0]
            for key, variable in term_vars.items():
                variable.set(item[key])
            term_enabled.set(bool(item["enabled"]))
            state["term_baseline"] = term_values()

        def new_term(check: bool = True) -> None:
            if check and term_values() != state["term_baseline"] and not messagebox.askyesno("尚未保存", "放弃当前词条的修改？", parent=window):
                return
            state["term_id"] = None
            for variable in term_vars.values():
                variable.set("")
            term_enabled.set(True)
            state["term_baseline"] = term_values()
            tree.selection_remove(tree.selection())

        def save_term() -> None:
            try:
                item = state["rows"].get(state["term_id"], {})
                entry_id = int(state["term_id"]) if state["term_id"] and item.get("channel_id") == self._glossary_channel else None
                entry_id = store.upsert(self._glossary_channel, *term_values()[:3], enabled=term_enabled.get(), entry_id=entry_id)
                state["term_id"] = str(entry_id)
                state["term_baseline"] = term_values()
                refresh()
                if not tree.exists(str(entry_id)):
                    search_var.set("")
                    refresh()
                tree.selection_set(str(entry_id))
                tree.see(str(entry_id))
                status.set("词条已保存。")
            except (ValueError, sqlite3.Error) as exc:
                messagebox.showerror("词条未保存", str(exc), parent=window)

        def change_terms(action: str) -> None:
            chosen = [state["rows"][key] for key in tree.selection()]
            if not chosen:
                status.set("请先选择词条；按住 Ctrl 或 Shift 可以多选。")
                return
            if action == "delete" and not messagebox.askyesno("删除词条", f"删除选中的 {len(chosen)} 条词条？", parent=window):
                return
            if action != "delete" and term_values() != state["term_baseline"] and not messagebox.askyesno("尚未保存", "放弃当前词条的修改？", parent=window):
                return
            try:
                if action == "delete" and any(item["channel_id"] != self._glossary_channel for item in chosen):
                    raise ValueError("全局词条请切换到“全局术语”删除；当前主播可停用它。")
                for item in chosen:
                    if item["channel_id"] != self._glossary_channel:
                        store.upsert(self._glossary_channel, item["term"], item["canonical"], item["category"], action == "enable")
                    else:
                        store.change_entries(self._glossary_channel, [item["id"]], action)
                new_term(False)
                refresh()
                status.set("词条已更新；主播范围的停用项会屏蔽对应全局词条。")
            except (ValueError, sqlite3.Error) as exc:
                messagebox.showerror("操作失败", str(exc), parent=window)

        def save_note() -> None:
            try:
                store.set_note(self._glossary_channel, note_text.get("1.0", "end-1c"))
                state["note_baseline"] = note_text.get("1.0", "end-1c")
                status.set("知识库已保存，下次录播总结与切片分析时生效。")
            except (ValueError, sqlite3.Error) as exc:
                messagebox.showerror("备注未保存", str(exc), parent=window)

        def bind_record() -> None:
            try:
                if record:
                    store.bind_recording(recording_id, self._glossary_channel)
                    refresh()
                    status.set("已关联当前主播；重新分析这条录播时生效。" if self._glossary_channel else "已恢复按直播间自动匹配；无匹配主播时使用全局术语。")
            except (ValueError, sqlite3.Error) as exc:
                messagebox.showerror("关联失败", str(exc), parent=window)

        def edit_channel(channel_id: str = "") -> None:
            profile = next((item for item in store.channels() if item["channel_id"] == channel_id), {})
            dialog = Toplevel(window)
            dialog.title("编辑主播" if channel_id else "添加主播")
            dialog.geometry("460x250")
            dialog.transient(window)
            form = ttk.Frame(dialog, padding=16)
            form.pack(fill=BOTH, expand=True)
            variables = {}
            for row, (key, label) in enumerate((("channel_id", "B 站 UID"), ("name", "主播名称"), ("room_id", "直播间号（可选）"))):
                ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=8)
                variables[key] = StringVar(value=profile.get(key, ""))
                entry = ttk.Entry(form, textvariable=variables[key], width=26, state="readonly" if key == "channel_id" and channel_id else "normal")
                entry.grid(row=row, column=1, sticky="ew", padx=(12, 0), pady=8)
            form.columnconfigure(1, weight=1)
            def save_channel() -> None:
                try:
                    if not may_discard():
                        return
                    store.save_channel(*(variables[key].get() for key in ("channel_id", "name", "room_id")))
                    rebuild_choices(variables["channel_id"].get().strip())
                    state["term_baseline"] = term_values()
                    state["note_baseline"] = note_text.get("1.0", "end-1c")
                    show_scope()
                    dialog.destroy()
                except (ValueError, sqlite3.Error) as exc:
                    messagebox.showerror("主播未保存", str(exc), parent=dialog)
            ttk.Button(form, text="保存主播", command=save_channel, bootstyle="primary").grid(row=3, column=1, sticky="e", pady=(14, 0))
            dialog.bind("<Escape>", lambda _event: dialog.destroy())

        def import_terms() -> None:
            source = filedialog.askopenfilename(parent=window, title="导入术语表", filetypes=(("术语表", "*.json *.md *.markdown"), ("所有文件", "*.*")))
            if not source:
                return
            try:
                path = Path(source)
                if path.stat().st_size > 2_000_000:
                    raise ValueError("导入文件不能超过 2 MB。")
                count = store.import_text(self._glossary_channel, path.read_text(encoding="utf-8-sig"), "json" if path.suffix.lower() == ".json" else "markdown")
                refresh()
                status.set(f"导入完成，共 {count} 条。")
                if note_text.get("1.0", "end-1c") == state["note_baseline"]:
                    note_text.delete("1.0", END)
                    note_text.insert("1.0", store.note(self._glossary_channel))
                    state["note_baseline"] = note_text.get("1.0", "end-1c")
            except (OSError, ValueError, sqlite3.Error) as exc:
                messagebox.showerror("导入失败", str(exc), parent=window)

        def export_terms() -> None:
            target = filedialog.asksaveasfilename(parent=window, title="导出术语表", defaultextension=".json", initialfile="glossary.json", filetypes=(("JSON", "*.json"),))
            if target:
                try:
                    core.write_json_atomic(Path(target), store.export_json(self._glossary_channel))
                    status.set("术语表和备注已导出为 Hikami-Go JSON 格式。")
                except (OSError, ValueError) as exc:
                    messagebox.showerror("导出失败", str(exc), parent=window)

        def select_candidate(_event: Any = None) -> None:
            selected = candidate_tree.selection()
            if not selected:
                return
            item = state["candidates"][selected[0]]
            version = tuple(item[key] for key in ("term", "canonical", "category", "confidence", "ai_review", "status"))
            dirty = state["candidate_id"] is not None and tuple(variable.get() for variable in candidate_vars.values()) != state["candidate_baseline"]
            if selected[0] == state["candidate_id"]:
                if version == state["candidate_version"] or dirty:
                    return
            elif dirty and not messagebox.askyesno("尚未保存", "放弃当前候选的写法修改？", parent=window):
                if state["candidate_id"] in state["candidates"]:
                    candidate_tree.selection_set(state["candidate_id"])
                return
            state["candidate_id"] = selected[0]
            state["candidate_version"] = version
            for key, variable in candidate_vars.items():
                variable.set(item[key])
            state["candidate_baseline"] = tuple(variable.get() for variable in candidate_vars.values())
            details.configure(state="normal")
            details.delete("1.0", END)
            details.insert("1.0", f"候选依据：{item['reason']}\nAI 复核：{item['ai_review'] or '尚未复核'}\n来源录播：#{item['first_session_id']} → #{item['last_session_id']} · 状态：{next(label for label, value in statuses.items() if value == item['status'])}")
            details.configure(state="disabled")

        def approve_candidates() -> None:
            selected = candidate_tree.selection()
            if not selected:
                status.set("请先选择待审核候选。")
                return
            try:
                edit = {key: value.get() for key, value in candidate_vars.items()} if len(selected) == 1 else None
                store.approve(self._glossary_channel, [int(key) for key in selected], edit)
                state["candidate_id"] = None
                refresh()
                status.set(f"已通过 {len(selected)} 条候选并加入当前主播词表。")
            except (ValueError, sqlite3.Error) as exc:
                messagebox.showerror("候选未通过", str(exc), parent=window)

        def reject_candidates() -> None:
            selected = candidate_tree.selection()
            if selected:
                try:
                    store.reject(self._glossary_channel, [int(key) for key in selected])
                    state["candidate_id"] = None
                    refresh()
                    status.set("候选已拒绝，不会加入正式词表。")
                except sqlite3.Error as exc:
                    messagebox.showerror("拒绝失败", str(exc), parent=window)

        def start_job(mode: str) -> None:
            try:
                source = state["recordings"].get(source_var.get()) if mode == "discover" else None
                snapshot = replace(self.settings)
                if source:
                    item = self.db.get_recording(source) or {}
                    room = self.db.get_room(str(item.get("room_id") or "")) or {}
                    snapshot.llm_model = str(room.get("llm_model") or snapshot.llm_model)
                started = self.service._start_glossary_job(self._glossary_channel, source, mode, snapshot)
                status.set("任务已开始，可继续使用软件。" if started else "相同术语任务正在运行。")
                refresh()
            except (ValueError, RuntimeError) as exc:
                status.set(str(exc))

        def close() -> bool:
            if not window.winfo_exists() or may_discard():
                window.destroy()
                return True
            return False

        self._glossary_refresh = refresh
        self._glossary_close = close
        scope_combo.bind("<<ComboboxSelected>>", show_scope)
        tree.bind("<<TreeviewSelect>>", select_term)
        candidate_tree.bind("<<TreeviewSelect>>", select_candidate)
        candidate_filter.bind("<<ComboboxSelected>>", lambda _event: refresh())
        search_var.trace_add("write", lambda *_args: refresh())
        window.protocol("WM_DELETE_WINDOW", close)
        window.bind("<Escape>", lambda _event: close())
        rebuild_choices(channel)
        show_scope()


    def _import_media(self) -> None:
        source = filedialog.askopenfilename(parent=self.root, title="选择视频或音频", filetypes=[("媒体文件", "*.mp4 *.mkv *.ts *.mov *.webm *.flv *.m4v *.mp3 *.wav *.m4a *.aac"), ("所有文件", "*.*")])
        if not source:
            return
        danmaku = filedialog.askopenfilename(parent=self.root, title="选择弹幕文件（可取消）", filetypes=[("弹幕/JSON", "*.jsonl *.json *.xml *.txt"), ("所有文件", "*.*")])
        title = simpledialog.askstring("导入媒体", "标题（可留空，使用文件名）：", parent=self.root) or Path(source).stem
        try:
            task_id = self.service.import_media(Path(source), Path(danmaku) if danmaku else None, title)
            self._select_notebook_tab("任务")
            self._append_log(f"媒体导入任务已创建：#{core.format_task_id(task_id)}")
        except Exception as exc:
            messagebox.showerror("导入失败", str(exc), parent=self.root)

    def _discover_replays(self) -> None:
        room_id = self._selected_iid(self.room_tree)
        if not room_id:
            room_id = simpledialog.askstring("发现回放", "输入直播间号：", parent=self.root) or ""
        if not room_id:
            return
        self.service.discover_replays(room_id)

    def _show_replay_picker(self, items: list[dict[str, Any]]) -> None:
        if not items:
            messagebox.showinfo("发现回放", "没有找到可用回放。", parent=self.root)
            return
        # Keep the picker lightweight and modal without introducing another
        # window class; a simple numbered prompt is adequate for 30 results.
        choices = "\n".join(f"{index + 1}. {item.get('title') or item.get('id')} ({item.get('length') or '未知时长'})" for index, item in enumerate(items[:30]))
        selected = simpledialog.askinteger("选择回放", choices + "\n\n输入序号：", parent=self.root, minvalue=1, maxvalue=min(30, len(items)))
        if selected is None:
            return
        item = items[selected - 1]
        try:
            task_id = self.service.download_replay(
                str(item.get("url") or item.get("bvid") or ""),
                str(item.get("title") or "回放"),
                source_liver_uid=str(item.get("source_liver_uid") or ""),
                source_liver_name=str(item.get("source_liver_name") or ""),
            )
            self._select_notebook_tab("任务")
            self._append_log(f"已加入回放下载任务：#{core.format_task_id(task_id)}")
        except Exception as exc:
            messagebox.showerror("下载失败", str(exc), parent=self.root)

    def _remove_room(self) -> None:
        room_id = self._selected_iid(self.room_tree)
        if not room_id:
            messagebox.showinfo("提示", "请先选择直播间。", parent=self.root)
            return
        if not messagebox.askyesno("确认移除", f"移除房间 {room_id}？历史录播不会被删除。", parent=self.root):
            return
        self.service.stop_recording(room_id)
        self.db.remove_room(room_id)
        self._refresh_rooms()

    def _toggle_room(self) -> None:
        room_id = self._selected_iid(self.room_tree)
        if not room_id:
            return
        room = self.db.get_room(room_id)
        if room:
            self.db.set_room_enabled(room_id, not bool(room["enabled"]))
            self._refresh_rooms()

    def _manual_start(self) -> None:
        room_id = self._selected_iid(self.room_tree)
        if room_id:
            self.service.start_recording(room_id)

    def _manual_stop(self) -> None:
        room_id = self._selected_iid(self.room_tree)
        if room_id:
            self.service.stop_recording(room_id)

    def _check_now(self) -> None:
        self.status_var.set("正在检查直播间…")
        self.service.control_executor.submit(self.service.check_now)

    def _refresh_rooms(self) -> None:
        active = self.service.active_room_ids()
        for item in self.room_tree.get_children():
            self.room_tree.delete(item)
        for room in self.db.list_rooms():
            room_id = str(room["room_id"])
            status = "录制中" if room_id in active else ("直播中" if room["live_status"] else "未开播")
            self.room_tree.insert("", END, iid=room_id, values=(room_id, room["name"], "是" if room["enabled"] else "否", status, room["last_title"], room["last_checked"]))
        self._update_table_state(self.room_tree)

    def _refresh_recordings(self) -> None:
        selected = self._selected_iid(self.recording_tree)
        for item in self.recording_tree.get_children():
            self.recording_tree.delete(item)
        for record in self.db.list_recordings():
            source_labels = {"live": "直播", "replay": "回放", "local": "本地"}
            self.recording_tree.insert("", END, iid=str(record["id"]), values=(record["id"], record["title"], core.STATUS_LABELS.get(record["status"], record["status"]), core.format_seconds(record["duration"]), source_labels.get(str(record.get("source_type") or "live"), record.get("source_type") or "直播"), record["room_id"], record["started_at"]))
        self._update_table_state(self.recording_tree)
        if selected and self.recording_tree.exists(selected):
            self.recording_tree.selection_set(selected)
            self._on_recording_selected()

    def _on_recording_selected(self) -> None:
        iid = self._selected_iid(self.recording_tree)
        self.reanalyze_button.configure(state="disabled")
        if not iid:
            return
        self.selected_recording_id = int(iid)
        record = self.db.get_recording(self.selected_recording_id)
        if not record:
            return
        if record.get("status") not in {"recording", "starting"}:
            self.reanalyze_button.configure(state="normal")
        self.summary_text.configure(state="normal")
        self.summary_text.delete("1.0", END)
        summary = record.get("summary") or "尚未生成总结。导入完成后自动处理；也可点击“重新 AI 总结切片”开始。"
        transcript_file = Path(str(record.get("transcript_path") or ""))
        if transcript_file.exists():
            try:
                package = json.loads(transcript_file.read_text(encoding="utf-8"))
                metadata = package.get("asr_metadata") if isinstance(package, dict) else {}
                if isinstance(metadata, dict):
                    provider = str(metadata.get("provider") or "").strip()
                    model = str(metadata.get("model") or "").strip()
                    detector = str(metadata.get("audio_detector") or "").strip()
                    speakers = metadata.get("speakers") if isinstance(metadata.get("speakers"), list) else []
                    languages = metadata.get("languages") if isinstance(metadata.get("languages"), list) else []
                    audio_labels = metadata.get("segment_audio_types") if isinstance(metadata.get("segment_audio_types"), list) else []
                    cloud_metrics = metadata.get("cloud_audio_metrics") if isinstance(metadata.get("cloud_audio_metrics"), dict) else {}
                    if provider or model or speakers or languages or audio_labels or cloud_metrics:
                        summary += "\n\nASR：" + (provider or "未知")
                        if model:
                            summary += "；模型 " + model
                        summary += f"；说话人 {len(speakers)} 个"
                        if languages:
                            summary += "；语言 " + ", ".join(str(item) for item in languages)
                        if audio_labels:
                            labels_text = {
                                "speech": "讲话",
                                "music": "歌曲/音乐",
                                "noise": "噪声/掌声",
                                "noEnergy": "静音",
                                "nonSpeech": "云端拒识的非语音",
                            }
                            summary += "；音频类型 " + ", ".join(labels_text.get(str(item), str(item)) for item in audio_labels)
                        if cloud_metrics.get("rejected_non_speech_seconds") is not None:
                            summary += f"；云端拒识非语音约 {float(cloud_metrics['rejected_non_speech_seconds']):.1f} 秒"
                        if detector:
                            summary += "；分类器 " + detector
            except (OSError, TypeError, json.JSONDecodeError):
                pass
        if record.get("error"):
            summary += "\n\n错误：" + str(record["error"])
        self.summary_text.insert("1.0", summary)
        self.summary_text.configure(state="disabled")
        for item in self.highlight_tree.get_children():
            self.highlight_tree.delete(item)
        try:
            highlights = json.loads(record.get("highlights_json") or "[]")
        except json.JSONDecodeError:
            highlights = []
        for index, item in enumerate(highlights):
            self.highlight_tree.insert("", END, iid=str(index), values=(core.format_seconds(item.get("render_start", item.get("start"))), core.format_seconds(item.get("render_end", item.get("end"))), f"{float(item.get('score') or 0):.1f}", f"{float(item.get('confidence') or 0):.2f}", item.get("title", ""), item.get("review_status", "candidate"), item.get("reason", "")))
        self._update_table_state(self.highlight_tree)

    def _reanalyze_recording(self) -> None:
        iid = self._selected_iid(self.recording_tree)
        if not iid:
            messagebox.showinfo("提示", "请先选择录播。", parent=self.root)
            return
        record = self.db.get_recording(int(iid))
        if not record:
            messagebox.showerror("无法重新总结", "所选录播已不存在，请刷新后重试。", parent=self.root)
            return
        if record.get("status") in {"recording", "starting"}:
            messagebox.showinfo("无法重新总结", "录播仍在写入，请结束录制后再操作。", parent=self.root)
            return
        if not Path(record["path"]).is_file():
            messagebox.showerror("无法重新总结", "录播文件不存在，请先补导入录播。", parent=self.root)
            return
        if not messagebox.askyesno("重新 AI 总结切片", f"是否重新对「{str(record['title'])[:100]}」进行 AI 总结切片？\n\n将更新总结与高光，并按当前投稿设置处理新切片。已有成片和稿件会保留。\n仅复用已校验时间轴的转写；没有或旧版转写时重新云端识别，可能产生 ASR 费用。", parent=self.root, default="no"):
            return
        try:
            task_id = self.service.analyze_recording(int(iid), force=True, reuse_transcript=core.can_reuse_transcript(record), run_pipeline=True)
            self._refresh_tasks()
            self._append_log(f"AI 总结切片任务 #{core.format_task_id(task_id)} 已加入；进行中的任务不会重复启动。")
        except Exception as exc:
            messagebox.showerror("重新总结失败", str(exc), parent=self.root)

    @staticmethod
    def _open_in_explorer(path: Path) -> None:
        path = path.resolve()
        if os.name == "nt":
            if path.is_file():
                subprocess.Popen(["explorer", "/select,", str(path)])
            else:
                os.startfile(str(path if path.exists() else path.parent))
        else:
            subprocess.Popen(["xdg-open", str(path if path.is_dir() else path.parent)])

    def _fit_navigation(self, event: Any) -> None:
        row_count = len(self._navigation_icons) + len(self.navigation_tree.get_children())
        row_height = min(40, max(28, event.height // row_count))
        if str(self.root.style.lookup("Navigation.Treeview", "rowheight")) != str(row_height):
            self.root.style.configure("Navigation.Treeview", rowheight=row_height)

    def _sync_navigation(self, _event: Any = None) -> None:
        selected = self.notebook.tab(self.notebook.select(), "text")
        if self.navigation_tree.selection() != (selected,):
            self.navigation_tree.selection_set(selected)
        for name, images in self._navigation_icons.items():
            self.navigation_tree.item(name, image=images[int(name == selected)])
        self.root._motion.cancel("page-art")

        def reveal_page():
            widgets = [self.root.nametowidget(self.notebook.select())]
            for widget in widgets:
                if isinstance(widget, CharacterArt):
                    reveal_art(widget)
                    break
                if isinstance(widget, PageHeading):
                    reveal_art(widget.orbits)
                    break
                widgets.extend(widget.winfo_children())

        self.root._motion.defer("page-switch", reveal_page)

    def _select_notebook_tab(self, name: str) -> None:
        for tab_id in self.notebook.tabs():
            if self.notebook.tab(tab_id, "text") == name:
                self.notebook.select(tab_id)
                break

    def _refresh_clips(self) -> None:
        selected = self._selected_iid(self.clip_tree)
        for item in self.clip_tree.get_children():
            self.clip_tree.delete(item)
        for clip in self.db.list_clips():
            review_status = str(clip.get("review_status") or "candidate")
            if core.is_legacy_heuristic_clip(clip):
                continue
            state = "需复核" if clip["status"] == "complete" and review_status == "rejected" else core.STATUS_LABELS.get(clip["status"], clip["status"])
            self.clip_tree.insert("", END, iid=str(clip["id"]), values=(clip["id"], clip["title"], core.format_seconds(clip["end_time"] - clip["start_time"]), state))
        self._update_table_state(self.clip_tree)
        if selected and self.clip_tree.exists(selected):
            self.clip_tree.selection_set(selected)
        self._on_clip_selected()

    def _on_clip_selected(self) -> None:
        iid = self._selected_iid(self.clip_tree)
        self.selected_clip_id = int(iid) if iid else None
        self._load_clip_video(self.db.get_clip(self.selected_clip_id) if self.selected_clip_id else None)
        for button in self.clip_preview_actions:
            button.configure(state="normal" if self.selected_clip_id else "disabled")
        if not self.selected_clip_id:
            self.clip_preview_title.set("还没有选择切片")
            self.clip_preview_info.set("选择左侧成片，查看封面、选题依据或播放视频。")
            self._clip_preview_source = None
            self._render_clip_preview()
            self.clip_evidence_text.configure(state="normal")
            self.clip_evidence_text.delete("1.0", END)
            self.clip_evidence_text.configure(state="disabled")
        if self.selected_clip_id:
            status, flags, metadata = self.db.clip_review(self.selected_clip_id)
            clip = self.db.get_clip(self.selected_clip_id) or {}
            self.clip_preview_title.set(str(clip.get("title") or ""))
            warning = core.visual_review_warning(metadata)
            visibility = core.PUBLISH_VISIBILITIES["self" if warning else self.settings.publish_visibility]
            tips = warning or "、".join(core.REVIEW_FLAG_LABELS.get(flag, flag) for flag in flags) or "未发现阻断项"
            self.clip_preview_info.set(f"{core.format_seconds(clip.get('start_time'))} — {core.format_seconds(clip.get('end_time'))}  ·  {core.STATUS_LABELS.get(status, status)}\n自动投稿：{core.PUBLISH_VISIBILITIES['self'] if flags or status == 'manual_review' else visibility} · 手动投稿可见性：{visibility}\n{tips}")
            self._clip_preview_source = None
            cover = Path(str(clip.get("thumbnail_path") or ""))
            if cover.is_file():
                try:
                    with Image.open(cover) as image:
                        self._clip_preview_source = image.convert("RGB")
                except OSError:
                    pass
            self._render_clip_preview()
            evidence = str(metadata.get("reason") or metadata.get("selection_reason") or "")
            editorial = metadata.get("editorial_review") or {}
            if editorial:
                evidence += "\n\n生成时的选题记录：" + str(editorial.get("reason") or "")
            review = metadata.get("visual_review") or {}
            if review:
                evidence += "\n\n画面复核：" + str(review.get("reason") or "")
            titles = metadata.get("title_candidates") or []
            if titles:
                evidence += "\n\n备选标题：\n" + "\n".join(str(title) for title in titles)
            self.clip_evidence_text.configure(state="normal")
            self.clip_evidence_text.delete("1.0", END)
            self.clip_evidence_text.insert("1.0", evidence or "暂无选题依据，可在录播页查看回顾。")
            self.clip_evidence_text.configure(state="disabled")
            if flags:
                self.status_var.set("切片风险：" + core.REVIEW_FLAG_LABELS.get(flags[0], flags[0]))
            elif status:
                self.status_var.set("切片状态：" + core.STATUS_LABELS.get(status, status))

    def _render_clip_preview(self) -> None:
        source = getattr(self, "_clip_preview_source", None)
        if source is None:
            self.clip_preview_label.configure(image="", text="暂无封面，请生成切片后查看" if self.selected_clip_id else "选择左侧切片，查看封面与选题依据", padding=(8, 16))
            return
        picture = source.copy()
        height = max(110, min(270, int(self.clip_preview_label.master.winfo_height() * 0.36)))
        picture.thumbnail((max(160, min(520, self.clip_preview_label.winfo_width() - 16)), height))
        self._clip_preview_image = ImageTk.PhotoImage(picture, master=self.root)
        self.clip_preview_label.configure(image=self._clip_preview_image, text="", padding=0)

    def _play_clip(self) -> None:
        clip = self.db.get_clip(self.selected_clip_id) if self.selected_clip_id else None
        if not clip:
            messagebox.showinfo("播放视频", "请先选择一个切片。", parent=self.root)
            return
        self._select_notebook_tab("切片")
        self.clip_details.select(self.clip_video_panel)
        if self._clip_player is None:
            self._clip_video_key = None
        self._load_clip_video(clip)
        self._clip_autoplay = self._clip_player is not None
        if self._clip_player and self._clip_player.ready:
            self._toggle_clip_video(play=True)

    def _load_clip_video(self, clip: dict[str, Any] | None) -> None:
        key = None
        path = Path(str((clip or {}).get("path") or ""))
        if clip:
            try:
                stat = path.stat()
                key = (clip["id"], str(path), clip.get("status"), stat.st_size, stat.st_mtime_ns)
            except OSError:
                key = (clip["id"], str(path), clip.get("status"), None, None)
        if key == self._clip_video_key:
            return
        self._dispose_clip_video()
        self._clip_video_key = key
        self.clip_seek_var.set(0)
        self.clip_time_var.set("00:00 / 00:00")
        self.clip_play_button.configure(state="disabled", text="播放")
        self.clip_seek.configure(state="disabled", to=1)
        self.clip_video_status.set("选择左侧切片，在这里查看视频。")
        self.clip_video_surface.delete("all")
        self.clip_video_surface.configure(background="#000000")
        if clip:
            if clip.get("status") != "complete":
                self.clip_video_status.set("切片尚未生成完成。完成后可在这里播放。")
                return
            try:
                self._clip_player = MediaFoundationPlayer(self.clip_video_surface.winfo_id(), path, self.clip_volume_var.get() / 100)
                self.clip_video_status.set("正在加载当前切片…")
                self._clip_video_after = self.root.after(50, self._poll_clip_video)
            except (OSError, RuntimeError, ValueError) as exc:
                self._clip_video_failed(exc)

    def _dispose_clip_video(self) -> None:
        if self._clip_video_after is not None:
            self.root.after_cancel(self._clip_video_after)
            self._clip_video_after = None
        self._clip_autoplay = self._clip_seeking = False
        player, self._clip_player = self._clip_player, None
        if player:
            try:
                player.close()
            except (OSError, RuntimeError) as exc:
                logging.warning("关闭内嵌播放器失败：%s", exc)

    def _clip_video_failed(self, error: Exception) -> None:
        self._dispose_clip_video()
        self.clip_video_status.set(str(error))
        self.clip_play_button.configure(state="disabled", text="播放")
        self.clip_seek.configure(state="disabled")

    def _poll_clip_video(self) -> None:
        self._clip_video_after = None
        player = self._clip_player
        if player is None:
            return
        try:
            player.poll()
            if player.ready:
                if self._clip_autoplay and self.clip_video_surface.winfo_ismapped():
                    player.play()
                    self._clip_autoplay = False
                self.clip_play_button.configure(state="normal", text="暂停" if player.playing_requested else "重播" if player.ended else "播放")
                self.clip_seek.configure(state="normal", to=player.duration)
                if not self._clip_seeking:
                    self.clip_seek_var.set(player.position)
                self.clip_time_var.set(f"{core.format_seconds(player.position)} / {core.format_seconds(player.duration)}")
                self.clip_video_status.set("播放结束，可重播或选择其他切片。" if player.ended else "正在播放" if player.playing else "已暂停" if player.position > 0 else "已就绪，点击播放。")
            self._clip_video_after = self.root.after(200, self._poll_clip_video)
        except (OSError, RuntimeError, ValueError) as exc:
            self._clip_video_failed(exc)

    def _toggle_clip_video(self, play: bool = False) -> None:
        player = self._clip_player
        if not player or not player.ready:
            return
        self._clip_autoplay = False
        try:
            if player.playing_requested and not play:
                player.pause()
            else:
                player.play()
        except (OSError, RuntimeError) as exc:
            self._clip_video_failed(exc)

    def _seek_clip_video(self, _event=None) -> None:
        try:
            if self._clip_player:
                self._clip_player.seek(self.clip_seek_var.get())
        except (OSError, RuntimeError, ValueError) as exc:
            self._clip_video_failed(exc)
        finally:
            self._clip_seeking = False

    def _set_clip_volume(self, value: str) -> None:
        if getattr(self, "_clip_player", None):
            try:
                self._clip_player.set_volume(float(value) / 100)
            except (OSError, RuntimeError, ValueError) as exc:
                self._clip_video_failed(exc)

    def _pause_clip_video(self, _event=None) -> None:
        self._clip_autoplay = False
        if self._clip_player and self._clip_player.ready:
            try:
                self._clip_player.pause()
            except (OSError, RuntimeError) as exc:
                self._clip_video_failed(exc)

    def _repaint_clip_video(self, _event=None) -> None:
        if self._clip_player:
            try:
                self._clip_player.update_video()
            except (OSError, RuntimeError) as exc:
                self._clip_video_failed(exc)

    def _open_cover_candidates(self) -> None:
        clip = self.db.get_clip(self.selected_clip_id) if self.selected_clip_id else None
        if clip:
            path = Path(clip["path"]).with_suffix(".cover-candidates.jpg")
            if path.is_file():
                try:
                    os.startfile(str(path.resolve()))
                except OSError as exc:
                    messagebox.showerror("无法打开画面", str(exc), parent=self.root)
            else:
                messagebox.showinfo("候选画面", "这条旧切片还没有候选画面；重新生成后会保存抽帧拼图。", parent=self.root)

    def _enqueue_clip(self) -> None:
        iid = self._selected_iid(self.clip_tree)
        if not iid:
            messagebox.showinfo("提示", "请先选择一个已完成的切片。", parent=self.root)
            return
        clip = self.db.get_clip(int(iid))
        if not clip or clip["status"] != "complete":
            messagebox.showerror("无法投稿", "只有已完成的切片才能加入队列。", parent=self.root)
            return
        try:
            self.service.enqueue_upload(int(iid))
            self._select_notebook_tab("投稿")
        except Exception as exc:
            messagebox.showerror("加入失败", str(exc), parent=self.root)

    def _refresh_uploads(self) -> None:
        selected = self._selected_iid(self.upload_tree)
        for item in self.upload_tree.get_children():
            self.upload_tree.delete(item)
        for upload in self.db.list_uploads():
            self.upload_tree.insert("", END, iid=str(upload["id"]), values=(upload["id"], upload["title"], core.STATUS_LABELS.get(upload["status"], upload["status"]), upload["bvid"], upload["clip_id"], upload["attempts"], upload["error"]))
        self._update_table_state(self.upload_tree)
        if selected and self.upload_tree.exists(selected):
            self.upload_tree.selection_set(selected)
            self._on_upload_selected()

    def _refresh_tasks(self) -> None:
        selected = self._selected_iid(self.task_tree)
        for item in self.task_tree.get_children():
            self.task_tree.delete(item)
        labels = {"analysis": "分析", "clip": "切片", "upload": "投稿", "replay_download": "回放下载", "media_import": "媒体导入"}
        for task in self.db.list_tasks():
            self.task_tree.insert(
                "",
                END,
                iid=str(task["id"]),
                values=(core.format_task_id(task["id"]), labels.get(str(task.get("kind")), task.get("kind")), core.STATUS_LABELS.get(task.get("status"), task.get("status")), f"{float(task.get('progress') or 0):.0f}%", task.get("message") or "", task.get("attempts") or 0, task.get("updated_at") or "", task.get("error") or ""),
            )
        self._update_table_state(self.task_tree)
        if selected and self.task_tree.exists(selected):
            self.task_tree.selection_set(selected)
            self._on_task_selected()

    def _on_task_selected(self) -> None:
        iid = self._selected_iid(self.task_tree)
        self.selected_task_id = int(iid) if iid else None

    def _cancel_selected_task(self) -> None:
        iid = self._selected_iid(self.task_tree)
        if iid:
            self.service.cancel_task(int(iid))

    def _retry_selected_task(self) -> None:
        iid = self._selected_iid(self.task_tree)
        if iid:
            self.service.retry_task(int(iid))

    def _retry_failed_tasks(self) -> None:
        count = self.service.retry_failed_tasks()
        self._append_log(f"已重新排队 {count} 个失败/取消任务")

    def _on_upload_selected(self) -> None:
        iid = self._selected_iid(self.upload_tree)
        self.selected_upload_id = int(iid) if iid else None
        if self.selected_upload_id:
            upload = self.db.get_upload(self.selected_upload_id)
            if upload:
                self.upload_title_var.set(str(upload.get("title") or ""))
                self.upload_tags_var.set(str(upload.get("tags") or ""))
                self.upload_tid_var.set(str(upload.get("tid") or core.DEFAULT_PUBLISH_TID))
                self.upload_description_text.delete("1.0", END)
                self.upload_description_text.insert("1.0", str(upload.get("description") or ""))

    def _save_upload_fields(self) -> None:
        if not self.selected_upload_id:
            messagebox.showinfo("提示", "请先选择投稿记录。", parent=self.root)
            return
        try:
            self.db.update_upload_fields(
                self.selected_upload_id,
                self.upload_title_var.get(),
                self.upload_description_text.get("1.0", END).strip(),
                self.upload_tags_var.get(),
                int(self.upload_tid_var.get().strip() or core.DEFAULT_PUBLISH_TID),
            )
            self._refresh_uploads()
            self._append_log(f"投稿 #{self.selected_upload_id} 字段已保存")
        except (TypeError, ValueError) as exc:
            messagebox.showerror("字段无效", str(exc), parent=self.root)

    def _submit_selected(self) -> None:
        iid = self._selected_iid(self.upload_tree)
        if iid:
            self.service.retry_upload(int(iid))

    def _retry_selected(self) -> None:
        iid = self._selected_iid(self.upload_tree)
        if iid:
            self.service.retry_upload(int(iid))

    def _check_login(self) -> None:
        self.status_var.set("正在检查 Bilibili 登录…")
        self.service.check_login()

    def _refresh_all(self) -> None:
        stats = self.db.stats()
        for key, variable in self.stat_vars.items():
            variable.set(str(stats[key]))
        self._refresh_dashboard(stats)
        self._refresh_rooms()
        self._refresh_recordings()
        self._refresh_clips()
        self._refresh_uploads()
        self._refresh_tasks()
        self._refresh_accounts()

    def _refresh_dashboard(self, stats: dict[str, int] | None = None) -> None:
        """Keep the workflow hub useful without duplicating database state."""
        if not hasattr(self, "dashboard_clip_tree"):
            return
        stats = stats or self.db.stats()
        active = len(self.service.active_room_ids())
        pending = sum(1 for task in self.db.list_tasks() if str(task.get("status")) in {"queued", "running", "waiting"})
        clips = [clip for clip in self.db.list_clips() if not core.is_legacy_heuristic_clip(clip)]
        completed_clips = sum(1 for clip in clips if clip.get("status") == "complete")
        self.dashboard_status_var.set(f"{active} 个房间录制中 · {pending} 个任务处理中 · {completed_clips} 个成片")
        for item in self.dashboard_clip_tree.get_children():
            self.dashboard_clip_tree.delete(item)
        for clip in clips[:8]:
            self.dashboard_clip_tree.insert("", END, iid=str(clip["id"]), values=(clip["id"], clip["title"], core.format_seconds(float(clip["end_time"]) - float(clip["start_time"])), core.STATUS_LABELS.get(clip.get("review_status"), "待检查"), core.STATUS_LABELS.get(clip.get("status"), "待处理")))
        for item in self.dashboard_task_tree.get_children():
            self.dashboard_task_tree.delete(item)
        labels = {"analysis": "分析", "clip": "切片", "upload": "投稿", "replay_download": "回放", "media_import": "导入"}
        for task in self.db.list_tasks(limit=8):
            self.dashboard_task_tree.insert("", END, values=(labels.get(str(task.get("kind")), task.get("kind") or ""), core.STATUS_LABELS.get(task.get("status"), "待处理"), f"{float(task.get('progress') or 0):.0f}%", task.get("message") or ""))
        self._update_table_state(self.dashboard_clip_tree)
        self._update_table_state(self.dashboard_task_tree)

    def _append_log(self, message: str | list[str]) -> None:
        messages = message if isinstance(message, list) else [message]
        self.log_lines.extend(f"[{datetime.now().strftime('%H:%M:%S')}] {item}" for item in messages)
        self.log_lines = self.log_lines[-400:]
        if hasattr(self, "log_text"):
            self.log_text.configure(state="normal")
            self.log_text.delete("1.0", END)
            self.log_text.insert("1.0", "\n".join(self.log_lines))
            self.log_text.see(END)
            self.log_text.configure(state="disabled")

    def _drain_events(self) -> None:
        if getattr(self, "_closing", False):
            return
        if window_interacting(self.root):
            # Defer data rebuilds only; Tk layout and painting stay live.
            self.root.after(60, self._drain_events)
            return
        messages = []
        refresh = False
        deadline = time.perf_counter() + 0.008
        try:
            # Give native movement/input messages a turn even if producers stay busy.
            for _ in range(64):
                if time.perf_counter() >= deadline:
                    break
                event = self.events.get_nowait()
                if event.get("kind") in {"qr_login", "llm_models", "glossary_job", "replays"} and messages:
                    self._append_log(messages)
                    messages.clear()
                if event.get("kind") == "qr_login":
                    self._handle_qr_login(event)
                    continue
                if event.get("kind") == "llm_models":
                    self._handle_llm_models(event)
                    continue
                if event.get("kind") == "glossary_job":
                    window = getattr(self, "_glossary_window", None)
                    if window and window.winfo_exists() and event["channel_id"] == self._glossary_channel:
                        self._glossary_status_var.set(event["message"])
                        if event.get("finished"):
                            self._glossary_refresh()
                    if event.get("finished"):
                        self._append_log(event["message"])
                    continue
                message = str(event.get("message") or "")
                if event.get("kind") == "media_tools":
                    self.setting_vars["ffmpeg_path"].set(event["ffmpeg"])
                    self.setting_vars["ffprobe_path"].set(event["ffprobe"])
                messages.append(message)
                self.status_var.set(message)
                if event.get("kind") == "replays":
                    items = (event.get("data") or {}).get("items")
                    if isinstance(items, list):
                        self._append_log(messages)
                        messages.clear()
                        self._show_replay_picker(items)
                refresh = True
        except queue.Empty:
            pass
        if not getattr(self, "_closing", False):
            if messages:
                self._append_log(messages)
            if refresh:
                self._refresh_all()
            self.root.after(16 if not self.events.empty() else 400, self._drain_events)

    def _on_close(self) -> None:
        if getattr(self, "_closing", False):
            return
        active = self.service.active_room_ids()
        if active and not messagebox.askyesno("确认退出", f"当前有 {len(active)} 个房间正在录制，退出会停止录制。确定退出？", parent=self.root):
            return
        glossary_window = getattr(self, "_glossary_window", None)
        if glossary_window and glossary_window.winfo_exists() and not self._glossary_close():
            return
        self._closing = True
        self._dispose_clip_video()
        self._close_qr_login()
        with contextlib.suppress(OSError):
            self.settings.save(self.settings_path)
        self.service.stop()
        # Release the file handler before destroying the window; Windows keeps
        # the log file locked until the handler is explicitly shut down.
        logging.shutdown()
        self.root.destroy()
