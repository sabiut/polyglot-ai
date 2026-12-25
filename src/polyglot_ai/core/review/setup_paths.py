"""Directory context for static setup inspection. Never consult the host filesystem."""

from dataclasses import dataclass
import posixpath


class Anywhere(str):
    """A literal suffix beneath an unknown directory."""


def relative(name):
    return (
        isinstance(name, str)
        and not isinstance(name, Anywhere)
        and not name.startswith(("/", "$", "~", "__substitution__"))
        and "://" not in name
    )


@dataclass(frozen=True)
class Directory:
    path: str | None = "."  # None means the base directory is unknown.

    def enter(self, target):
        if (
            self.path is None
            or not target
            or not relative(target)
            or "$" in target
            or "__substitution__" in target
        ):
            return Directory(None)
        return Directory(posixpath.normpath(posixpath.join(self.path, target)))

    def resolve(self, name):
        if not relative(name):
            return name
        if self.path is None:
            return Anywhere(name)
        return posixpath.normpath(posixpath.join(self.path, name))

    def paths(self, names):
        for name in names:
            yield self.resolve(name)
