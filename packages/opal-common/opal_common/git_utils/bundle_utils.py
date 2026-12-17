from pathlib import Path

from opal_common.schemas.policy import (  # noqa: TC002  # inspect.signature evaluates annotations
    DataModule,
    PolicyBundle,
    RegoModule,
)


class BundleUtils:
    """Orders the modules of a policy bundle as its manifest does."""

    MAX_INDEX = 10000

    @staticmethod
    def sorted_policy_modules_to_load(
        bundle: PolicyBundle,
        ignore: object = None,  # noqa: ARG004  # kept in the public signature, unused
    ) -> list[RegoModule]:
        """Policy modules sorted according to manifest."""
        manifest_paths = [Path(path) for path in bundle.manifest]

        def key_function(module: RegoModule) -> int:
            """This method reduces the module to a number that can be act as sorting key.

            the number is the index in the manifest list, so basically
            we sort according to manifest.
            """
            try:
                return manifest_paths.index(Path(module.path))
            except ValueError:
                return BundleUtils.MAX_INDEX

        return sorted(bundle.policy_modules, key=key_function)

    @staticmethod
    def sorted_data_modules_to_load(bundle: PolicyBundle) -> list[DataModule]:
        """Data modules sorted according to manifest."""
        manifest_paths = [Path(path) for path in bundle.manifest]

        def key_function(module: DataModule) -> int:
            try:
                return manifest_paths.index(Path(module.path))
            except ValueError:
                return BundleUtils.MAX_INDEX

        return sorted(bundle.data_modules, key=key_function)

    @staticmethod
    def sorted_policy_modules_to_delete(bundle: PolicyBundle) -> list[Path]:
        """The policy modules the bundle deletes, in the order it lists them."""
        if bundle.deleted_files is None:
            return []
        # already sorted
        return bundle.deleted_files.policy_modules

    @staticmethod
    def sorted_data_modules_to_delete(bundle: PolicyBundle) -> list[Path]:
        """The data modules the bundle deletes, in the order it lists them."""
        if bundle.deleted_files is None:
            return []
        # already sorted
        return bundle.deleted_files.data_modules
