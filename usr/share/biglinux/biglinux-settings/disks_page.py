"""Disks and partitions: which internal disks become available at startup.

Every value shown comes from `bigmount --config-list`, read again after each
change; nothing is cached. Option changes go through Big-Mount's privileged
helper and apply after the computer restarts; the repair of a view-only NTFS
disk applies at once. The words on screen come from disks_model.
"""

import logging
import os
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

import disks_model as model  # noqa: E402
from base_page import BaseSettingsPage, _  # noqa: E402
from config import ngettext  # noqa: E402

logger = logging.getLogger("biglinux-settings")

# The Plasma confirmation for a restart: it asks before anything closes
LOGOUT_PROMPT = ("org.kde.LogoutPrompt", "/LogoutPrompt", "org.kde.LogoutPrompt")

FS_NAMES = {
    "ntfs": "NTFS",
    "vfat": "FAT32",
    "exfat": "exFAT",
    "ext4": "ext4",
    "btrfs": "Btrfs",
    "xfs": "XFS",
    "f2fs": "F2FS",
}


def _row(row_class, **props):
    """A row of plain text: labels, models, folders and file names come from
    the disks, and a "&" or "<" in them must show as typed. Markup is off
    before any text is set, so GTK never parses it."""
    row = row_class(use_markup=False)
    for name, value in props.items():
        row.set_property(name, value)
    return row


def _value_factory():
    """ComboRow value shown whole; the subtitle beside it wraps instead.

    The stock factory cuts the value short ("lown…") beside a long subtitle.
    """
    factory = Gtk.SignalListItemFactory()
    factory.connect("setup", lambda _factory, item: item.set_child(Gtk.Label(xalign=1)))
    factory.connect(
        "bind",
        lambda _factory, item: item.get_child().set_label(item.get_item().get_string()),
    )
    return factory


def _permission_labels():
    return {
        "shared": _("Every account"),
        "owner": _("Only the owner account; the others just view"),
        "private": _("Only the owner account; the others have no access"),
    }


def _driver_labels():
    return {
        "lowntfs-3g": "lowntfs-3g",
        "ntfs-3g": "ntfs-3g",
        "kernel": _("Linux kernel"),
    }


def _driver_subtitle(value):
    """What VALUE does."""
    if value == "kernel":
        return _(
            "Linux kernel driver: faster, with limits. A disk that needs to be checked "
            "stays view only. Files one account creates are view only for the other "
            'accounts. Deleting or renaming a file with ? * < > or " in its name makes '
            "the whole disk view only."
        )
    if value == "ntfs-3g":
        return _(
            "ntfs-3g: like lowntfs-3g, but it cannot treat upper and lower case as the same."
        )
    return _(
        "lowntfs-3g: recommended, the one BigLinux has always used. It saves even to a "
        "disk that needs to be checked and shares new files with every account."
    )


def _restart_available():
    """The Plasma restart confirmation exists in this session (blocking call)."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        for method in ("ListNames", "ListActivatableNames"):
            reply = bus.call_sync(
                "org.freedesktop.DBus",
                "/org/freedesktop/DBus",
                "org.freedesktop.DBus",
                method,
                None,
                GLib.VariantType("(as)"),
                Gio.DBusCallFlags.NONE,
                -1,
                None,
            )
            if LOGOUT_PROMPT[0] in reply.unpack()[0]:
                return True
    except GLib.Error as error:
        logger.info("No session bus to ask for a restart: %s", error.message)
    return False


class DisksPage(BaseSettingsPage):
    def __init__(self, main_window, **kwargs):
        super().__init__(main_window, **kwargs)
        self._admin = model.is_admin()
        content = self.create_scrolled_content(
            _("Disks and partitions"),
            _(
                "The disks inside this computer that become available by themselves when "
                "it starts. Nothing here deletes your files or formats disks. Option "
                "changes apply after the computer restarts."
            )
            + " "
            + model.password_sentence(self._admin),
        )
        # Shown once something was saved in this session: it stays true until
        # the next startup, unlike a toast. A list, not a PreferencesGroup:
        # the search filter owns the visibility of every group on the page.
        self.saved_notice = Gtk.ListBox(
            selection_mode=Gtk.SelectionMode.NONE, visible=False
        )
        self.saved_notice.add_css_class("boxed-list")
        self.saved_row = _row(
            Adw.ActionRow,
            title=_("Changes saved"),
            subtitle=_("Restart the computer to apply them. It can be now or later."),
        )
        self.saved_row.add_prefix(Gtk.Image(icon_name="emblem-ok-symbolic"))
        self.restart_button = Gtk.Button(
            label=_("Restart…"), valign=Gtk.Align.CENTER, visible=False
        )
        self.restart_button.connect("clicked", self._on_restart)
        self.saved_row.add_suffix(self.restart_button)
        self.saved_notice.append(self.saved_row)
        content.append(self.saved_notice)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        content.append(self.body)

        self._load_generation = 0
        self._reading = False
        self._data = None
        self._controls = {}
        self._expanded = set()
        self._focus_key = None

    # --- loading -----------------------------------------------------------

    def refresh(self) -> None:
        """Read the disks again when the page is shown; rebuild the rows only
        if they changed, so a name being typed stays."""
        if self.body.get_sensitive() and not self._reading:
            self.sync_all_switches_async(rebuild_same=False)

    def sync_all_switches_async(self, on_done=None, rebuild_same=True) -> None:
        """Read the disks in a worker; the page shows "reading" meanwhile."""
        self._load_generation += 1
        generation = self._load_generation
        command = model.bigmount_path()
        if command is None:
            self._data = None
            self.body.set_sensitive(True)
            self._show_error(
                _("A system component is missing"),
                _(
                    "The program that makes the disks available at startup (Big-Mount) "
                    "is not installed. Install the big-mount package and open this page "
                    "again."
                ),
                "",
                retry=False,
            )
            if on_done is not None:
                on_done()
            return
        if self._data is None:
            self._show_loading()
        self._reading = True

        def _read():
            try:
                result = model.read_config_list(command)
            except model.ListError as error:
                result = error
            GLib.idle_add(
                self._on_loaded,
                generation,
                result,
                _restart_available(),
                on_done,
                rebuild_same,
            )

        threading.Thread(target=_read, daemon=True).start()

    def _on_loaded(self, generation, result, can_restart, on_done, rebuild_same):
        if generation == self._load_generation:
            self._reading = False
            # Held insensitive since a write, so nothing is clicked on a
            # state that was not saved
            self.body.set_sensitive(True)
            self.restart_button.set_visible(can_restart)
            if isinstance(result, model.ListError):
                self._data = None
                if result.needs_update:
                    self._show_error(
                        _("This page needs a system update"),
                        _("Update the system and open this page again."),
                        str(result),
                    )
                else:
                    self._show_error(
                        _("Could not read the disks"),
                        _("Nothing was changed. Try again.")
                        + " "
                        + model.keeps_happening(),
                        str(result),
                    )
            elif rebuild_same or result != self._data:
                self._data = result
                self._build(result)
        if on_done is not None:
            on_done()
        return False

    def _clear_body(self):
        self._remember_expanded()
        if self._controls:
            # Search results hold the rows about to be replaced: search again
            # once the new ones are in
            GLib.idle_add(self.main_window.refresh_search_results)
        self._controls = {}
        self._forget_widget_data(self.body)
        child = self.body.get_first_child()
        while child:
            following = child.get_next_sibling()
            self.body.remove(child)
            child = following

    def _show_loading(self):
        self._clear_body()
        status = Adw.StatusPage(title=_("Reading the disks…"))
        status.set_child(Adw.Spinner(height_request=32))
        self.body.append(status)

    def _show_error(self, title, description, detail, retry=True):
        self._clear_body()
        status = Adw.StatusPage(
            icon_name="dialog-warning-symbolic", title=title, description=description
        )
        box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER
        )
        if retry:
            again = Gtk.Button(label=_("Try again"), halign=Gtk.Align.CENTER)
            again.add_css_class("pill")
            again.add_css_class("suggested-action")
            again.connect("clicked", lambda _b: self.sync_all_switches_async())
            box.append(again)
        if detail:
            box.append(self._details_expander(detail))
        status.set_child(box)
        self.body.append(status)

    def _details_expander(self, detail):
        """Technical details, closed by default, selectable and copyable."""
        expander = Gtk.Expander(label=_("Technical details"))
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        label = Gtk.Label(label=detail, wrap=True, selectable=True, xalign=0)
        label.add_css_class("monospace")
        box.append(label)
        copy = Gtk.Button(label=_("Copy"), halign=Gtk.Align.START)
        copy.connect("clicked", lambda _b: self._copy(detail))
        box.append(copy)
        expander.set_child(box)
        return expander

    def _copy(self, text):
        self.get_clipboard().set(text)
        self.main_window.show_toast(_("Details copied"))

    # --- building ----------------------------------------------------------

    def _build(self, data):
        scroll = self.scrolled.get_vadjustment().get_value()
        self._clear_body()
        partitions = data["partitions"]
        # Device order, not the boot's: a row stays in place when it changes
        managed = sorted(
            (p for p in partitions if p.get("decision") in model.MANAGED_DECISIONS),
            key=model.device_order,
        )
        unmanaged = sorted(
            (p for p in partitions if p.get("decision") in model.UNMANAGED_DECISIONS),
            key=model.device_order,
        )
        absent = [p for p in partitions if p.get("decision") == "absent"]

        self._build_turned_off(data)

        warnings = sum(1 for p in managed if model.needs_attention(data, p))
        if warnings:
            description = ngettext(
                "{} disk with a warning. Open the row with the warning sign to see what to do.",
                "{} disks with a warning. Open the rows with the warning sign to see what to do.",
                warnings,
            ).format(warnings)
        else:
            description = _(
                "If you change nothing here, everything keeps working as it is."
            )
        group = self.create_group(_("Disks of this computer"), description, "disks")
        if managed:
            for partition in managed:
                self._build_disk(group, partition, data)
        else:
            group.add(
                _row(
                    Adw.ActionRow,
                    title=_(
                        "This computer has no other internal disk to make available"
                    ),
                )
            )
        self.body.append(group)

        self._build_general(data)

        if unmanaged:
            group = self.create_group(_("Others"), "", "disks")
            others = _row(
                Adw.ExpanderRow,
                title=_("Partitions the system looks after by itself"),
                subtitle=ngettext(
                    "{} partition. There is nothing to adjust here.",
                    "{} partitions. There is nothing to adjust here.",
                    len(unmanaged),
                ).format(len(unmanaged)),
                expanded="others" in self._expanded,
            )
            self._controls[("others", "expander")] = others
            self._add(group, others, [_("partition"), "fstab", "EFI"])
            for partition in unmanaged:
                row = _row(
                    Adw.ActionRow,
                    title=self._title(partition),
                    subtitle=model.status_text(partition),
                )
                row.set_subtitle_selectable(True)
                self._add(others, row, [partition.get("device", "")])
            self.body.append(group)

        if absent:
            group = self.create_group(
                _("Disks that are not connected"),
                _(
                    "Options kept for disks that are not in this computer now. Removing "
                    "the options does not touch the files on the disk."
                ),
                "disks",
            )
            for partition in absent:
                name = model.disk_name(partition)
                row = _row(
                    Adw.ActionRow, title=name, subtitle=model.status_text(partition)
                )
                row.set_subtitle_selectable(True)
                remove = Gtk.Button(label=_("Remove options"), valign=Gtk.Align.CENTER)
                remove.update_property(
                    [Gtk.AccessibleProperty.LABEL],
                    [_("Remove the saved options of {}").format(name)],
                )
                remove.connect("clicked", self._on_forget, partition)
                row.add_suffix(remove)
                self._add(group, row, ["UUID"])
            self.body.append(group)

        GLib.idle_add(self._restore_view, scroll)

    def _restore_view(self, scroll):
        self.scrolled.get_vadjustment().set_value(scroll)
        widget = self._controls.get(self._focus_key)
        if widget is not None:
            widget.grab_focus()
        self._focus_key = None
        return False

    def _remember_expanded(self):
        for key, widget in self._controls.items():
            if key[1] == "expander":
                if widget.get_expanded():
                    self._expanded.add(key[0])
                else:
                    self._expanded.discard(key[0])

    def _build_turned_off(self, data):
        """The service off, or /etc/bigmountall-no: no disk becomes available
        at startup, whatever each row says. Above the list it affects."""
        if data.get("service_enabled", True) and not data.get(
            "automount_disabled_by_file"
        ):
            return
        group = Adw.PreferencesGroup()
        row = _row(
            Adw.ActionRow,
            title=_("The disks are not becoming available at startup"),
            subtitle=_(
                "This was turned off for the whole computer. Until it is turned on "
                "again, no disk in the list below becomes available by itself."
            ),
        )
        icon = Gtk.Image(icon_name="dialog-warning-symbolic")
        icon.add_css_class("warning")
        row.add_prefix(icon)
        turn_on = Gtk.Button(label=_("Turn On"), valign=Gtk.Align.CENTER)
        turn_on.add_css_class("suggested-action")
        turn_on.connect(
            "clicked",
            lambda _button: self._write(model.turn_on_argv(), ("global", "AUTOMOUNT")),
        )
        row.add_suffix(turn_on)
        group.add(row)
        self.body.append(group)

    def _build_general(self, data):
        values = data["global"]
        group = self.create_group(
            _("General options"),
            _("They apply to every disk that has no choice of its own."),
            "disks",
        )
        mount = _row(
            Adw.SwitchRow,
            title=_("Make the disks available when the computer starts"),
            subtitle=_(
                "When off, only the disks with this option turned on in their own row "
                "become available."
            ),
            active=values.get("AUTOMOUNT") == "yes",
        )
        self._bind_switch(mount, "global", "AUTOMOUNT")
        self._add(group, mount, [_("automount"), _("mount")])

        advanced = _row(
            Adw.ExpanderRow,
            title=_("Advanced options"),
            subtitle=_("Accounts, NTFS driver and other technical options"),
            expanded="global" in self._expanded,
        )
        self._controls[("global", "expander")] = advanced
        self._set_wd(advanced, "path_title", _("General options"))
        self._add(group, advanced, [])
        choices = [(label, value) for value, label in _permission_labels().items()]
        perms = self._combo(
            _("Who can change the files"),
            _(
                "Applies to disks in a Windows format (NTFS, exFAT and FAT). Disks in a "
                "Linux format keep their own permissions."
            ),
            choices,
            values.get("PERMISSIONS"),
            "global",
            "PERMISSIONS",
        )
        self._add(advanced, perms, [_("permissions"), _("shared")])
        owner = self._combo(
            _("Account that owns the files"),
            _(
                "On disks in a Windows format, every file appears as belonging to this account."
            ),
            self._owner_choices(data),
            values.get("OWNER"),
            "global",
            "OWNER",
        )
        self._add(advanced, owner, [_("owner"), _("user"), "Steam"])
        driver = self._driver_combo(data, values.get("NTFS_DRIVER"), "global", None)
        self._add(advanced, driver, ["NTFS", "ntfs-3g", _("driver")])
        self._add(
            advanced,
            self._setuid_switch(
                values.get("NOSUID"),
                "global",
                _(
                    "Leave it off. Needed only to use another Linux system stored on these "
                    "disks (chroot or container). When on, a program stored there can act "
                    "as administrator of this computer."
                ),
            ),
            ["setuid", "suid"],
        )
        self.body.append(group)

    def _build_disk(self, group, partition, data):
        uuid = partition["uuid"]
        effective = partition["effective"]
        mountpoints = partition.get("mountpoints") or []
        # By device: clones share a UUID but are separate rows
        row_key = partition.get("device") or uuid
        expander = _row(
            Adw.ExpanderRow,
            title=self._title(partition),
            subtitle=model.status_text(partition),
            expanded=row_key in self._expanded,
        )
        if model.needs_attention(data, partition):
            icon = Gtk.Image(icon_name="dialog-warning-symbolic")
            icon.add_css_class("warning")
            icon.update_property([Gtk.AccessibleProperty.LABEL], [_("Needs attention")])
            expander.add_suffix(icon)
        elif model.protected_by_choice(partition):
            icon = Gtk.Image(icon_name="changes-prevent-symbolic")
            icon.update_property(
                [Gtk.AccessibleProperty.LABEL], [_("Protected against changes")]
            )
            expander.add_suffix(icon)
        self._controls[(row_key, "expander")] = expander
        # A search result inside it says which disk it belongs to
        self._set_wd(expander, "path_title", model.disk_name(partition))
        self._add(
            group,
            expander,
            [
                partition.get("device", ""),
                partition.get("fstype", ""),
                _("disk"),
                _("partition"),
            ],
        )

        remedy = model.remedy(partition)
        if remedy is not None:
            title, text, copy_details = remedy
            row = _row(Adw.ActionRow, title=title, subtitle=text)
            row.set_subtitle_selectable(True)
            icon = Gtk.Image(
                icon_name="dialog-warning-symbolic", valign=Gtk.Align.START
            )
            icon.add_css_class("warning")
            row.add_prefix(icon)
            if copy_details:
                copy = Gtk.Button(label=_("Copy details"), valign=Gtk.Align.CENTER)
                report = model.report_text(partition)
                copy.connect("clicked", lambda _b: self._copy(report))
                row.add_suffix(copy)
            self._add(expander, row, ["Windows", _("repair")])

        if model.ntfsfix_offered(partition):
            row = _row(
                Adw.ActionRow,
                title=_("No longer use Windows on this computer?"),
                subtitle=_(
                    "BigLinux can make a basic repair so the disk accepts files again."
                ),
            )
            repair = Gtk.Button(label=_("Allow saving again…"), valign=Gtk.Align.CENTER)
            repair.connect("clicked", lambda _b: self._confirm_ntfsfix(partition))
            row.add_suffix(repair)
            self._add(expander, row, ["ntfsfix", "chkdsk", _("repair")])

        if mountpoints:
            folder = _row(Adw.ActionRow, title=_("Folder"), subtitle=mountpoints[0])
            folder.add_css_class("property")
            folder.set_subtitle_selectable(True)
            open_button = Gtk.Button(label=_("Open"), valign=Gtk.Align.CENTER)
            open_button.update_property(
                [Gtk.AccessibleProperty.LABEL],
                [_("Open the folder of {}").format(model.disk_name(partition))],
            )
            open_button.connect("clicked", lambda _b: self._open_folder(mountpoints[0]))
            folder.add_suffix(open_button)
            self._add(expander, folder, [_("folder"), "Steam"])
            self._add_contains(expander, mountpoints[0])

        clones = model.clones(data, partition)
        if clones:
            shared = _row(
                Adw.ActionRow,
                title=_("Same options as {}").format(", ".join(clones)),
                subtitle=_(
                    "These disks have the same internal identifier, usually because one is "
                    "an exact copy (clone) of the other. Every change made here applies to "
                    "all of them."
                ),
            )
            shared.add_prefix(Gtk.Image(icon_name="dialog-warning-symbolic"))
            self._add(expander, shared, ["UUID"])

        mount = _row(
            Adw.SwitchRow,
            title=_("Make available when the computer starts"),
            subtitle=_(
                "When off, the disk does not appear at startup, and programs that use its "
                "folder (such as Steam) do not find it."
            ),
            active=effective.get("MOUNT") == "yes",
        )
        self._bind_switch(mount, uuid, "MOUNT")
        self._add(expander, mount, [_("mount")])

        readonly = _row(
            Adw.SwitchRow,
            title=_("Protect against changes (read-only)"),
            subtitle=_(
                "BigLinux only reads this disk: nothing on it can be saved, changed or "
                "deleted. Useful to protect Windows."
            ),
            active=effective.get("READONLY") == "yes",
        )
        self._bind_switch(readonly, uuid, "READONLY")
        self._add(expander, readonly, [_("read-only"), _("protect")])

        self._build_more(expander, partition, data, row_key)

    def _add_contains(self, expander, path):
        """ "Contains": the disk's first names, read in a worker the first time
        the row opens, so the page never wakes a sleeping disk by itself."""
        row = _row(Adw.ActionRow, title=_("Contains"), visible=False)
        row.add_css_class("property")
        row.set_subtitle_selectable(True)
        self._add(expander, row, [])

        started = False

        def _read():
            text = model.contains_text(path)
            GLib.idle_add(_show, text)

        def _show(text):
            if text is not None:
                row.set_subtitle(text)
                row.set_visible(True)
            return False

        def _expanded(widget, _pspec=None):
            nonlocal started
            if widget.get_expanded() and not started:
                started = True
                threading.Thread(target=_read, daemon=True).start()

        expander.connect("notify::expanded", _expanded)
        _expanded(expander)

    def _build_more(self, expander, partition, data, row_key):
        uuid = partition["uuid"]
        stored = partition.get("settings", {})
        effective = partition["effective"]
        glob = data["global"]
        more = _row(
            Adw.ExpanderRow,
            title=_("More options"),
            subtitle=(
                _("Folder name, accounts and compatibility with Windows")
                if model.is_ntfs(partition)
                else _("Folder name and technical options")
            ),
            expanded=row_key + "#more" in self._expanded,
        )
        self._controls[(row_key + "#more", "expander")] = more
        self._set_wd(more, "path_title", model.disk_name(partition))
        self._add(expander, more, [])

        self._build_name(more, partition)

        if model.has_option_permissions(partition):
            perm_labels = _permission_labels()
            choices = [
                (
                    _("General ({})").format(
                        perm_labels.get(glob.get("PERMISSIONS"), "")
                    ),
                    "",
                )
            ]
            choices += [(label, value) for value, label in perm_labels.items()]
            perms = self._combo(
                _("Who can change the files"),
                _(
                    "This disk is protected, so no one changes files. This option still "
                    "decides who can see them."
                )
                if effective.get("READONLY") == "yes"
                else "",
                choices,
                stored.get("PERMISSIONS", ""),
                uuid,
                "PERMISSIONS",
            )
            self._add(more, perms, [_("permissions")])
            owner_choices = self._owner_choices(data)
            owner_labels = dict((v, label) for label, v in owner_choices)
            choices = [
                (_("General ({})").format(owner_labels.get(glob.get("OWNER"), "")), "")
            ] + owner_choices
            owner = self._combo(
                _("Account that owns the files"),
                "",
                choices,
                stored.get("OWNER", ""),
                uuid,
                "OWNER",
            )
            self._add(more, owner, [_("owner")])
        else:
            fs_name = FS_NAMES.get(partition.get("fstype"), partition.get("fstype", ""))
            row = _row(
                Adw.ActionRow,
                title=_("Accounts and permissions"),
                subtitle=_(
                    "This disk uses a Linux format ({}), which keeps the owner and "
                    "permissions of each file."
                ).format(fs_name),
            )
            self._add(more, row, [_("permissions")])

        if model.is_ntfs(partition):
            general = _driver_labels().get(glob.get("NTFS_DRIVER"), "")
            driver = self._driver_combo(
                data,
                stored.get("NTFS_DRIVER", ""),
                uuid,
                _("General ({})").format(general),
            )
            self._add(more, driver, ["NTFS", _("driver")])
            case = _row(
                Adw.SwitchRow,
                title=_("Treat upper and lower case as the same"),
                subtitle=_(
                    "As on Windows: “Save.dat” and “save.dat” are the same file. Turn it "
                    "on if a Windows game does not find files that are on the disk. With "
                    "this on, a file cannot be renamed by changing only upper and lower case."
                ),
                active=effective.get("IGNORE_CASE") == "yes",
            )
            if not model.ignore_case_available(partition):
                case.set_sensitive(False)
                case.set_subtitle(_("Not available with the ntfs-3g driver."))
            self._bind_switch(case, uuid, "IGNORE_CASE")
            self._add(more, case, [_("case"), "Steam"])
        self._add(
            more,
            self._setuid_switch(
                effective.get("NOSUID"),
                uuid,
                _(
                    "Leave it off. Needed only to use another Linux system stored on this "
                    "disk (chroot or container). When on, a program stored there can act "
                    "as administrator of this computer."
                ),
            ),
            ["setuid"],
        )
        details = _row(
            Adw.ActionRow,
            title=_("Technical details"),
            subtitle=model.technical_details(partition),
        )
        details.add_css_class("property")
        details.set_subtitle_selectable(True)
        self._add(more, details, ["UUID", partition.get("device", "")])
        reset = _row(
            Adw.ButtonRow, title=_("Restore the original options of this disk…")
        )
        reset.connect("activated", lambda _row: self._confirm_reset(partition, row_key))
        reset.set_sensitive(bool(stored))
        self._add(more, reset, [])

    def _build_name(self, more, partition):
        uuid = partition["uuid"]
        name = partition.get("settings", {}).get("NAME", "")
        entry = _row(
            Adw.EntryRow,
            title=_("Fixed folder name"),
            text=name,
            show_apply_button=True,
        )
        preview = _row(
            Adw.ActionRow,
            subtitle=_(
                "With a fixed name, the folder stays the same even if the disk is renamed. "
                "Fixing the current folder changes nothing now. If you type a different "
                "name, the folder changes after restarting, and programs that use it (such "
                "as a Steam library) stop finding it until you point them to the new one."
            ),
        )
        preview.set_title_selectable(True)
        folder = model.current_folder(partition)
        if not name and folder:
            fix = Gtk.Button(label=_("Fix the current folder"), valign=Gtk.Align.CENTER)
            fix.update_property(
                [Gtk.AccessibleProperty.LABEL],
                [_("Fix the current folder of {}").format(model.disk_name(partition))],
            )
            current = os.path.basename(folder)
            fix.connect(
                "clicked",
                lambda _b: self._write(
                    model.set_argv(uuid, [("NAME", current)]), (uuid, "NAME")
                ),
            )
            preview.add_suffix(fix)

        def _changed(row):
            kind, text = model.name_check(self._data or {}, partition, row.get_text())
            preview.set_title(text)
            for css in ("error", "warning"):
                if css == kind:
                    row.add_css_class(css)
                else:
                    row.remove_css_class(css)
            row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [text])

        def _apply(row):
            text = row.get_text()
            if model.name_check(self._data or {}, partition, text)[0] != "error":
                self._write(model.set_argv(uuid, [("NAME", text)]), (uuid, "NAME"))

        # A stored NAME that another partition also uses shows its conflict at once
        _changed(entry)
        entry.connect("changed", _changed)
        entry.connect("apply", _apply)
        self._controls[(uuid, "NAME")] = entry
        self._add(more, entry, [_("folder"), "Steam"])
        self._add(more, preview, [])

    # --- control helpers -----------------------------------------------------

    def _add(self, parent, row, keywords):
        self._register_search_metadata(row, parent, keywords)
        if isinstance(parent, Adw.ExpanderRow):
            parent.add_row(row)
        else:
            parent.add(row)

    @staticmethod
    def _owner_choices(data):
        me = GLib.get_user_name()
        choices = [(_("The last account that logged in"), "last-login")]
        for user in data["users"]:
            full = user.get("full_name") or ""
            label = (
                f"{full} ({user['name']})"
                if full and full != user["name"]
                else user["name"]
            )
            if user["name"] == me:
                label = _("{} (your account)").format(label)
            choices.append((label, user["name"]))
        return choices

    def _combo(self, title, subtitle, choices, current, target, key):
        """ComboRow over (label, value) choices; picking one writes KEY=value."""
        labels = Gtk.StringList.new([label for label, _value in choices])
        row = _row(Adw.ComboRow, title=title, model=labels)
        # The popup keeps the stock rows, with their check mark
        row.set_list_factory(row.get_factory())
        row.set_factory(_value_factory())
        if subtitle:
            row.set_subtitle(subtitle)
        values = [value for _label, value in choices]
        if current not in values:
            # A value this page has no label for (an account removed since)
            labels.append(current)
            values.append(current)
        row.set_selected(values.index(current))

        def _picked(combo, _pspec):
            value = values[combo.get_selected()]
            if value != current:
                self._write(model.set_argv(target, [(key, value)]), (target, key))

        row.connect("notify::selected", _picked)
        self._controls[(target, key)] = row
        return row

    def _driver_combo(self, data, current, target, general_label):
        labels = _driver_labels()
        choices = [
            (labels[value], value)
            for value in model.driver_values(data.get("kernel_ntfs", False))
        ]
        if current == "kernel" and not data.get("kernel_ntfs"):
            choices.append((labels["kernel"], "kernel"))
        if general_label is not None:
            choices.insert(0, (general_label, ""))
        effective = current or data["global"].get("NTFS_DRIVER")
        return self._combo(
            _("NTFS driver"),
            _driver_subtitle(effective),
            choices,
            current,
            target,
            "NTFS_DRIVER",
        )

    def _setuid_switch(self, nosuid, target, subtitle):
        row = _row(
            Adw.SwitchRow,
            title=_("Allow programs with special privileges (setuid)"),
            subtitle=subtitle,
            active=nosuid == "no",
        )
        self._bind_switch(row, target, "NOSUID", inverted=True)
        return row

    def _bind_switch(self, row, target, key, inverted=False):
        def _toggled(switch, _pspec):
            on = switch.get_active() != inverted
            self._write(
                model.set_argv(target, [(key, "yes" if on else "no")]), (target, key)
            )

        row.connect("notify::active", _toggled)
        self._controls[(target, key)] = row

    def _title(self, partition):
        size = GLib.format_size(partition["size"]) if partition.get("size") else ""
        return model.disk_title(partition, size)

    def _open_folder(self, path):
        launcher = Gtk.FileLauncher(file=Gio.File.new_for_path(path))

        def _done(source, result):
            try:
                source.launch_finish(result)
            except GLib.Error as error:
                self._show_alert(_("Could not open the folder"), error.message)

        launcher.launch(self.main_window, None, _done)

    # --- writing -------------------------------------------------------------

    def _on_forget(self, _widget, partition):
        self._write(model.reset_argv(partition), (partition["uuid"], "expander"))

    def _hold(self, focus_key):
        """Hold the page until the read after a write: a read already in
        flight shows the state from before it, so its answer is dropped. The
        window stays alive until the write reports its outcome."""
        self._focus_key = focus_key
        self.body.set_sensitive(False)
        self._load_generation += 1
        self.main_window.change_started()

    def _write(self, argv, focus_key):
        """Run the helper in a worker, then read the real state again."""
        self._hold(focus_key)

        def _run():
            returncode, stderr = model.run_helper(argv)
            GLib.idle_add(self._on_written, *model.outcome(returncode, stderr))

        threading.Thread(target=_run, daemon=True).start()

    def _on_written(self, result, body, detail):
        if result == "saved":
            self.saved_notice.set_visible(True)
        elif result == "cancelled":
            self.main_window.show_toast(body)
        else:
            self._show_alert(_("The change was not saved"), body, detail)
        self.sync_all_switches_async()
        self.main_window.change_finished()
        return False

    def _on_restart(self, _button):
        def _failed(error):
            self._show_alert(_("Could not restart"), error.message)

        def _called(bus, result):
            try:
                bus.call_finish(result)
            except GLib.Error as error:
                _failed(error)

        def _connected(_source, result):
            try:
                bus = Gio.bus_get_finish(result)
            except GLib.Error as error:
                _failed(error)
                return
            bus.call(
                *LOGOUT_PROMPT,
                "promptReboot",
                None,
                None,
                Gio.DBusCallFlags.NONE,
                -1,
                None,
                _called,
            )

        Gio.bus_get(Gio.BusType.SESSION, None, _connected)

    def _confirm_reset(self, partition, row_key):
        name = model.disk_name(partition)
        body = _(
            "The choices made for this disk on this page are removed, and it follows the "
            "general options again. No file is changed."
        )
        stored_name = partition.get("settings", {}).get("NAME")
        if stored_name:
            body += "\n\n" + _(
                "Its folder goes back to following the disk's name after restarting. "
                "Programs that use the current folder ({}), such as a Steam library, will "
                "need to be pointed to the new one."
            ).format(
                model.current_folder(partition) or model.folder_preview(stored_name)
            )
        dialog = Adw.AlertDialog(
            heading=_("Restore the original options of “{}”?").format(name), body=body
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("restore", _("Restore"))
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")

        def _response(_dialog, response):
            if response == "restore":
                self._write(model.reset_argv(partition), (row_key, "expander"))

        dialog.connect("response", _response)
        dialog.present(self.main_window)

    def _confirm_ntfsfix(self, partition):
        name = model.disk_name(partition)
        body = "\n\n".join(
            [
                _(
                    "If you still use Windows on this computer, the safest way is to "
                    "cancel and let Windows check the disk."
                ),
                _(
                    "Are there important files on this disk with no other copy? Cancel and "
                    "copy them to another disk or USB stick first. While the disk is view "
                    "only, it can be copied."
                ),
                _(
                    "This repair fixes basic errors and removes the block that keeps the "
                    "disk view only. It does not delete files, but it changes the internal "
                    "organization of the disk: if the disk has a more serious problem, the "
                    "repair may not solve it or may make it worse. Windows will also skip "
                    "the automatic check it would make of this disk the next time it started."
                ),
                _(
                    "First close whatever is using this disk, such as Steam, a game or a "
                    "file window open on it. If something is still using it, nothing is "
                    "changed and this page tells you."
                )
                + " "
                + model.password_sentence(self._admin),
            ]
        )
        dialog = Adw.AlertDialog(
            heading=_("Allow saving to “{}” again?").format(name), body=body
        )
        dialog.set_extra_child(
            self._details_expander(f"ntfsfix -d {partition['device']}")
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("repair", _("Allow Saving"))
        dialog.set_default_response("cancel")
        dialog.set_close_response("cancel")
        dialog.connect("response", self._on_ntfsfix_response, partition)
        dialog.present(self.main_window)

    def _on_ntfsfix_response(self, _dialog, response, partition):
        if response != "repair":
            return
        self._hold((partition["device"], "expander"))
        argv = model.ntfsfix_argv(partition["device"])
        name = model.disk_name(partition)

        def _run():
            returncode, stderr = model.run_helper(argv)
            GLib.idle_add(
                self._on_ntfsfix_done,
                partition["device"],
                name,
                *model.ntfsfix_outcome(returncode, stderr, name),
            )

        threading.Thread(target=_run, daemon=True).start()

    def _on_ntfsfix_done(self, device, name, result, heading, body, detail):
        if result == "cancelled":
            self.main_window.show_toast(body)
            self.sync_all_switches_async()
            self.main_window.change_finished()
        elif result == "alert":
            self._show_alert(heading, body, detail)
            self.sync_all_switches_async()
            self.main_window.change_finished()
        else:
            # Ran: only the state read again says whether it worked
            self.sync_all_switches_async(lambda: self._after_repair(device, name))
        return False

    def _after_repair(self, device, name):
        partition = next(
            (
                p
                for p in (self._data or {}).get("partitions", [])
                if p.get("device") == device
            ),
            None,
        )
        status = (partition or {}).get("status") or {}
        if partition is not None and status.get("state") == "rw":
            self.main_window.show_toast(_("You can save to “{}” again.").format(name))
        else:
            self._show_alert(
                _("Saving to “{}” is still blocked").format(name),
                _(
                    "The repair ran, but the disk is still view only. The safest way now "
                    "is to check the disk in Windows."
                )
                + " "
                + model.keeps_happening(),
                f"{device}: state={status.get('state', '')} reason={status.get('reason', '')}",
            )
        self.main_window.change_finished()

    def _show_alert(self, heading, body, detail=""):
        dialog = Adw.AlertDialog(heading=heading, body=body)
        if detail:
            dialog.set_extra_child(self._details_expander(detail))
        dialog.add_response("close", _("Close"))
        dialog.set_default_response("close")
        dialog.present(self.main_window)
