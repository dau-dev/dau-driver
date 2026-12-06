from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class Abi3WheelHook(BuildHookInterface):
    def initialize(self, version, build_data):
        # hatch-cpp tags for the build interpreter and counts bundled C libraries as Python extensions.
        _, _, platform = build_data["tag"].split("-")
        if not platform.startswith("pyemscripten_"):
            build_data["tag"] = f"cp312-abi3-{platform}"
