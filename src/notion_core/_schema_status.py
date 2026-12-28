"""Rules for changing Status options and checking the result."""

from notion_core._schema_rules import (
    Data,
    allowed_fields,
    checked_label,
    membership,
    require_same,
)

_GROUPS = {"To-do", "In progress", "Complete"}


def merge_options(config: Data, patch: Data) -> None:
    if "default_option" not in config:
        raise ValueError
    delta = allowed_fields(patch["status"], {"options"})["options"]
    if not isinstance(delta, list) or not delta:
        raise ValueError
    retained = {opt["id"]: {"id": opt["id"]} for opt in config["options"]}
    names = {opt["name"].strip().casefold() for opt in config["options"]}
    groups = {group["name"] for group in config["groups"]} & _GROUPS
    new = []
    for item in delta:
        if "id" in item:
            allowed_fields(item, {"id", "color", "description", "group"})
            entry = retained[item["id"]]
            if len(entry) != 1 or len(item) == 1:
                raise ValueError
            entry.update(item)
        else:
            allowed_fields(item, {"name", "color", "description", "group"})
            name = checked_label(item["name"]).casefold()
            if name in names or "color" not in item or "group" not in item:
                raise ValueError
            names.add(name)
            new.append(item)
        if "group" in item and item["group"] not in groups:
            raise ValueError
    if len(names) > 1000:
        raise ValueError
    patch["status"]["options"] = [*retained.values(), *new]


def verify_status(before: Data, actual: Data, sent: Data) -> None:
    old, current = before["status"], actual["status"]
    members = membership(old)
    require_same({**before, "status": None}, {**actual, "status": None})
    retained = {item["id"]: item for item in old["options"]}
    # membership has already checked uniqueness. The global array need not
    # follow PATCH order, even when each group's retained members do.
    by_id = {item["id"]: item for item in current["options"]}
    by_name = {item["name"]: item for item in current["options"]}
    for change in sent["status"]["options"]:
        option = by_id[change["id"]] if "id" in change else by_name[change["name"]]
        uid = option["id"]
        fields = {k: v for k, v in change.items() if k != "group"}
        if "id" in change:
            original = retained[change["id"]]
            if "group" in original and "group" in change:
                fields["group"] = change["group"]
            require_same(original | fields, option)
        elif (
            uid in retained
            or option.get("is_default", False) is not False
            or option.get("default", False) is not False
            or any(option.get(k) != v for k, v in fields.items())
            or option.get("description") != fields.get("description")
        ):
            raise ValueError
        if "group" in change:
            members[uid] = change["group"]
    require_same(members, membership(current))

    def metadata(config: Data) -> Data:
        groups = [{**group, "option_ids": None} for group in config["groups"]]
        return {**config, "options": None, "groups": groups}

    require_same(metadata(old), metadata(current))
    # New and moved options may be interleaved, but retained members stay ordered.
    for prior, final in zip(old["groups"], current["groups"], strict=True):
        left, right = prior["option_ids"], final["option_ids"]
        retained_ids = set(left).intersection(right)
        require_same(
            [i for i in left if i in retained_ids],
            [i for i in right if i in retained_ids],
        )
