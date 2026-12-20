import sys
import logging
import argparse
import os
from pydantic import ValidationError
import qubesadmin
from .config import eval_config
from .apply import apply
from .switch import switch_templates, _flake_argument_to_qixos_config_dir
from .relock import relock
from .errors import ConfigError, DuplicateVmName, GlobalDefaultVmError, NixError, NoBaseTemplateError, NoDispVmTemplateError, NoNetVmError, QixosSwitchError, QubesError, RenameError, LocalFlakeError, RelockError, VmStillReferencedError
from .qrexec.protocol import OomKillerError, SinceLast
from .state import get_managed_vms, diff, validate


logging.basicConfig(
    level=os.environ.get("QIXOS_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(since_last)s %(levelname)s: %(message)s",
    stream=sys.stderr,
)
# On the handler, which unlike a logger's own filters sees every logger's records.
logging.getLogger().handlers[0].addFilter(SinceLast())


log = logging.getLogger("qixos")


def cmd_apply(args, app):
    log.info("apply")
    config = eval_config(args.flake, app.local_name)
    apply(app, config, config.seed_template.name, args.flake)
    if not args.no_switch:
        switch_templates(config, app, args.flake, update_lockfile=args.update, print_log=args.print_from_templates)


def cmd_switch(args, app):
    log.info("switch")
    config = eval_config(args.flake, app.local_name)
    switch_templates(config, app, args.flake, only=args.only, update_lockfile=args.update, print_log=args.print_from_templates)


def cmd_relock(args, app):
    log.info("relock")
    relock(eval_config(args.flake, app.local_name), _flake_argument_to_qixos_config_dir(args.flake), app.local_name, args.input, args.print_from_disposable)


def cmd_diff(args, app):
    log.info("diff")
    config = eval_config(args.flake, app.local_name)
    managed = get_managed_vms(app, config.management_tag)
    validate(app, config, args.flake)
    vm_changes = diff(app, config, managed)

    print("Templates to create:")
    if not vm_changes.templatevms_to_create:
        print("  none")
    else:
        for name in vm_changes.templatevms_to_create.keys():
            print(f"  + {name}")

    print("Appvms to create:")
    if not vm_changes.appvms_to_create:
        print("  none")
    else:
        for name in vm_changes.appvms_to_create.keys():
            print(f"  + {name}")

    print("Standalones to create:")
    if not vm_changes.standalonevms_to_create:
        print("  none")
    else:
        for name in vm_changes.standalonevms_to_create.keys():
            print(f"  + {name}")

    print("To delete:")
    if not vm_changes.appvms_to_delete and not vm_changes.templatevms_to_delete and not vm_changes.standalonevms_to_delete:
        print("  none")
    else:
        for name in vm_changes.appvms_to_delete.keys():
            print(f"  - {name}")
        for name in vm_changes.templatevms_to_delete.keys():
            print(f"  - {name}")
        for name in vm_changes.standalonevms_to_delete.keys():
            print(f"  - {name}")

    print("To reconcile:")
    print("  templates:")
    if not vm_changes.reconcile_diff.app_vms_templates:
        print("  none")
    else:
        for name, template in vm_changes.reconcile_diff.app_vms_templates.items():
            print(f"    ~ {name} -> {template}")

    print("  properties:")
    if not vm_changes.reconcile_diff.properties:
        print("  none")
    else:
        for vm_name, props in vm_changes.reconcile_diff.properties.items():
            print(f"    ~ {vm_name}")
            for name, value in props.items():
                print(f"       {name} -> {value}")

    print("  delete on removal:")
    if not vm_changes.reconcile_diff.delete_on_removal:
        print("  none")
    else:
        for vm_name, delete_on_removal in vm_changes.reconcile_diff.delete_on_removal.items():
            print(f"    ~ {vm_name} -> {delete_on_removal}")

    print("  volumes:")
    if not vm_changes.reconcile_diff.volumes:
        print("  none")
    else:
        for vm_name, volumes in vm_changes.reconcile_diff.volumes.items():
            print(f"    ~ {vm_name}")
            for volume, size in volumes.items():
                print(f"       {volume} -> {size} bytes")


def main():
    parser = argparse.ArgumentParser(prog="qixos-rebuild")
    parser.add_argument("--flake", required=True, help="URL to qixosConfigurations flake")
    sub = parser.add_subparsers(dest="command", required=True)

    p_apply = sub.add_parser("apply", help="Apply config and switch templates")
    p_apply.add_argument("--no-switch", action="store_true", help="Skip template switching")
    p_apply.add_argument(
        "--update",
        action="store_true",
        help="Update the generated lockfile in each template"
    )
    p_apply.add_argument(
        "--print-from-templates",
        action="store_true",
        help="Show what each template and standalone logs while it switches. It is text from qubes that build nube configs"
    )
    p_apply.set_defaults(func=cmd_apply)

    p_switch = sub.add_parser("switch", help="Switch templates without applying VM config")
    p_switch.add_argument(
        "--only",
        type=lambda s: s.split(","),
        default=None,
        help="Comma separated list of templates to switch"
    )
    p_switch.add_argument(
        "--update",
        action="store_true",
        help="Update the generated lockfile in each template"
    )
    p_switch.add_argument(
        "--print-from-templates",
        action="store_true",
        help="Show what each template and standalone logs while it switches. It is text from qubes that build nube configs"
    )
    p_switch.set_defaults(func=cmd_switch)

    p_relock = sub.add_parser(
        "relock",
        help="Re-lock inline families' inputs, localFlakes and the flakes config vaults serve from refs/qixos/live",
    )
    p_relock.add_argument(
        "--input",
        action="append",
        help="Update only this input of the inline families that have it. Can be given more than once"
    )
    p_relock.add_argument(
        "--print-from-disposable",
        action="store_true",
        help="Show what the disposables print while they lock. It is text from qubes that fetched from the network"
    )
    p_relock.set_defaults(func=cmd_relock)

    p_diff = sub.add_parser("diff", help="Show what would change without applying")
    p_diff.set_defaults(func=cmd_diff)

    args = parser.parse_args()

    app = qubesadmin.Qubes()

    try:
        args.func(args, app)
    # TODO: a ValidationError's message SHOULD BE MADE WAY MORE READABLE
    except (ConfigError, DuplicateVmName, GlobalDefaultVmError, LocalFlakeError, NixError,
            NoBaseTemplateError, NoDispVmTemplateError, NoNetVmError, OomKillerError,
            QixosSwitchError, QubesError, RelockError, RenameError, ValidationError,
            VmStillReferencedError) as e:
        print(e, file=sys.stderr)
    else:
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
