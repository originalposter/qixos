class NixError(Exception):
    pass


class QubesError(Exception):
    pass


class ConfigError(Exception):
    pass


class QixosSwitchError(Exception):
    pass


class RelockError(Exception):
    pass


class RenameError(Exception):
    def __init__(self, error_msg: str) -> None:
        super().__init__("rename error:", error_msg)

    @classmethod
    def src_missing(cls, from_vm_name: str, to_vm_name: str) -> "RenameError":
        return cls(f"could not rename '{from_vm_name}' to '{to_vm_name}' due to '{from_vm_name}' being missing")

    @classmethod
    def duplicate_renames(cls, src_vm_name: str) -> "RenameError":
        return cls(f"multiple vms being renamed from '{src_vm_name}'")

    @classmethod
    def rename_to_itself(cls, vm_name: str) -> "RenameError":
        return cls(f"renaming '{vm_name}' to itself")


class NoBaseTemplateError(Exception):
    def __init__(self, base_template_name: str) -> None:
        super().__init__(f"the seed template {base_template_name}, which new templates are cloned from, could not be found. If the qube has another name, such as the <admin>-base-template of an older install, set `seedTemplate.name` to it. Otherwise make sure the qixos admin VM has permission to list it.")


class NoNetVmError(Exception):
    def __init__(self, net_vm: str, using_vm_name: str) -> None:
        super().__init__(f"netvm '{net_vm}' could not be found. Make sure qixos admin VM has permission to list it. Required by '{using_vm_name}'")


class NoDispVmTemplateError(Exception):
    def __init__(self, dispvm_template: str, using_vm_name: str) -> None:
        super().__init__(f"defaultDispvm '{dispvm_template}' could not be found, or does not set templateForDispvms. Required by '{using_vm_name}'")


class DuplicateVmName(Exception):
    def __init__(self, duplicate_vm_name: str) -> None:
        super().__init__(f"found duplicate vms with the name '{duplicate_vm_name}'. Make sure only 1 VM has this name in the configuration.")


class VmStillReferencedError(Exception):
    def __init__(self, vm_name: str, references: list[tuple[str, str]]) -> None:
        named = ", ".join(f"'{who}' as its {prop}" for who, prop in sorted(references))
        super().__init__(
            f"'{vm_name}' is still named by {named}, and this config keeps {'them' if len(references) > 1 else 'it'}, "
            "so qubes would refuse to remove it. Point them elsewhere, or remove them in "
            "the same apply."
        )


class GlobalDefaultVmError(Exception):
    def __init__(self, vm_name: str, prop: str, inheritors: int) -> None:
        super().__init__(
            f"'{vm_name}' is the qubes-wide default {prop}, which {inheritors} managed "
            "qube(s) inherit, so qubes would refuse to remove it. Change that default in "
            "dom0 before removing this qube."
        )


# TODO: Should specify which family this pertains to
class LocalFlakeError(Exception):
    def __init__(self, error_msg: str) -> None:
        super().__init__(error_msg)

    @classmethod
    def copy_dir_relative(cls) -> "LocalFlakeError":
        return cls("copyDir is not allowed to be a relative path")

    @classmethod
    def path_absolute_with_copy_dir(cls) -> "LocalFlakeError":
        return cls("path can not be an absolute path when copyDir is set")

    @classmethod
    def not_in_a_git_repo(cls, path) -> "LocalFlakeError":
        return cls(f"{path} is not in a git repo; give it a copyDir to ship it without git")

    @classmethod
    def could_not_pack(cls, root) -> "LocalFlakeError":
        return cls(f"could not pack {root} to send it, for the reason above")
