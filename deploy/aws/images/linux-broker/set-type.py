"""Create or update an environment type from a JSON definition, as the AWS page's type editor does.

    ARMATURE_SERVER_CONFIG=<server.yaml> python set-type.py type.json --actor <admin username> \
        [--image ami-...] [--enable | --disable]

An existing type of the same name keeps its image and enabled state unless a flag changes them. A new one
without --image gets a placeholder AMI id, so keep it disabled until the real image is set.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from sqlalchemy import select

from armature.server import environments
from armature.server.config import load_config
from armature.server.db import make_engine, utcnow
from armature.server.db.schema import environment_types, users

PLACEHOLDER_IMAGE = "ami-" + "0" * 17


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("definition", type=Path)
    parser.add_argument("--actor", required=True, help="the admin the audit log names")
    parser.add_argument("--image", help="the AMI to set")
    state = parser.add_mutually_exclusive_group()
    state.add_argument("--enable", dest="enabled", action="store_const", const=True)
    state.add_argument("--disable", dest="enabled", action="store_const", const=False)
    args = parser.parse_args()
    body = json.loads(args.definition.read_text(encoding="utf-8"))
    engine = make_engine(load_config(None).database_url)
    try:
        with engine.begin() as conn:
            actor = conn.execute(select(users.c.id).where(users.c.username == args.actor,
                                                          users.c.is_admin.is_(True))).scalar()
            if actor is None:
                print(f"No admin named {args.actor}.", file=sys.stderr)
                return 1
            existing = conn.execute(select(environment_types)
                                    .where(environment_types.c.name == body["name"])).first()
            if existing is not None:
                body = {**body, "image": existing.image, "enabled": bool(existing.enabled)}
            if args.image:
                body["image"] = args.image
            body.setdefault("image", PLACEHOLDER_IMAGE)
            if args.enabled is not None:
                body["enabled"] = args.enabled
            if body.get("enabled") is not False and body["image"] == PLACEHOLDER_IMAGE:
                print("Set the type's image with --image before enabling it.", file=sys.stderr)
                return 1
            row = environments.set_type(conn, body, type_id=existing.id if existing else None, actor_id=actor,
                                        now=utcnow(), ip=None)
    except environments.EnvError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print(f"{row.name} {row.id}: image {row.image}, {'enabled' if row.enabled else 'disabled'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
