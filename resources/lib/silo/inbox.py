"""The active profile's Silo notification inbox. Reading the list never marks it read."""

from urllib.parse import quote


def available(client):
    caps = client.request("GET", "/notifications/capabilities")
    return (caps.get("state") == "available" and caps.get("allowed") is True
            and (caps.get("in_app") or {}).get("enabled") is True)


def unread_count(client):
    count = client.request("GET", "/notifications/unread-count").get("count")
    return count if type(count) is int and count >= 0 else None


def page(client, unread=False, cursor=None):
    params = {"status": "unread" if unread else "all", "limit": 40}
    if cursor:
        params["cursor"] = cursor
    data = client.request("GET", "/notifications", params=params)
    profile = str(client.store.get("profile_id") or "")
    rows = [item for item in data.get("items") or [] if isinstance(item, dict) and item.get("id")
            and profile and str(item.get("profile_id")) == profile]
    pagination = data.get("page") or {}
    following = pagination.get("next_cursor") if pagination.get("has_more") else None
    return rows, data.get("read_cutoff"), following


def describe(row):
    title = row.get("series_title") or str(row.get("type") or "Notification").replace("_", " ").capitalize()
    season, episode = row.get("season_number"), row.get("episode_number")
    code = "S{}E{}".format(season, episode) if None not in (season, episode) else ""
    detail = " · ".join(str(part) for part in (code, row.get("episode_title"), str(row.get("created_at") or "")[:10])
                        if part)
    return ("" if row.get("read_at") else "●  ") + title, detail


def mark_read(client, row):
    if not row.get("read_at") and str(row.get("profile_id")) == str(client.store.get("profile_id")):
        client.request("POST", "/notifications/{}/read".format(quote(str(row["id"]), safe="")))


def mark_all(client, cutoff):
    # The opaque cutoff belongs to the displayed snapshot. New arrivals stay unread.
    if cutoff:
        client.request("POST", "/notifications/read-all", {"through": cutoff})


def open_inbox(application):
    """Kodi's details list supports poster thumbnails, secondary labels and remote navigation."""
    import xbmcgui

    client = application.client.background_client()
    dialog = application.dialog
    unread, cursors, selected = False, [None], 0
    while client.scope_current():
        rows, cutoff, following = page(client, unread, cursors[-1])
        choices = [("filter", xbmcgui.ListItem(label="Show all" if unread else "Show unread only"))]
        if cutoff and any(not row.get("read_at") for row in rows):
            choices.append(("read", xbmcgui.ListItem(label="Mark all as read")))
        if len(cursors) > 1:
            choices.append(("previous", xbmcgui.ListItem(label="Newer notifications")))
        for row in rows:
            title, detail = describe(row)
            item = xbmcgui.ListItem(label=title, label2=detail)
            poster = client.image_url(row)
            if poster:
                item.setArt({"thumb": poster, "icon": poster})
            choices.append((row, item))
        if following and following not in cursors:
            choices.append(("next", xbmcgui.ListItem(label="Older notifications")))
        heading = "Unread notifications" if unread else "Notifications"
        if not rows:
            heading = "No unread notifications" if unread else "No notifications"
        selected = dialog.select(heading, [item for _, item in choices], useDetails=True,
                                 preselect=min(selected, len(choices) - 1))
        if selected < 0 or not client.scope_current():
            return
        action = choices[selected][0]
        if action == "filter":
            unread, cursors = not unread, [None]
        elif action == "read":
            if dialog.yesno("Notifications", "Mark all current notifications as read?"):
                mark_all(client, cutoff)
                cursors = [None]
        elif action == "next":
            cursors.append(following)
        elif action == "previous":
            cursors.pop()
        else:
            mark_read(client, action)
            content_id = action.get("episode_id") or action.get("series_id")
            if content_id and client.scope_current():
                application.guard(lambda: application.open_item({"content_id": content_id}))
            if unread:
                cursors = [None]
            continue
        selected = 0
