# Plugin images

Plugins are Python distributions that must be installed in the image of
proTES: nothing is installed at runtime, and the Helm chart keeps the root
file system of the containers read-only. The published images of proTES
have FOCA's built-in plugins, four routing plugins from foca-plugins
(`generic.routing.random`, enabled by default, and `tes.routing.distance`,
`generic.routing.carbon` and `tes.routing.carbon`, which admins enable
explicitly, see [Plugins](plugins.md#pipelines)), its data placement
plugin (`tes.data.placement`, also not enabled, see [Data
placement](plugins.md#data-placement-opt-in)), its energy label plugin
(`tes.metrics.energy-label`, also not enabled, see [Energy
labels](plugins.md#energy-labels-opt-in)), and the plugins
`tes.metrics.usage` and `tes.cache.tasks` (also not enabled, see [Measured
usage](plugins.md#measured-usage-opt-in) and [Counting repeated
tasks](plugins.md#counting-repeated-tasks-opt-in));
there is no image with all plugins, as plugins come from several
repositories, in many combinations. To deploy other plugins, or to add data
that plugins need (e.g., the GeoIP database of the offline provider of
`tes.routing.distance`), build an image derived from a release image of proTES with
the recipe of this page: it installs exactly the distribution files that you
pinned, reviewed and verified, and nothing else. Then enable the plugins in
the config (see [Plugins](plugins.md)): installed is not enabled.

This page is the reference for the files of the recipe. For images that you
deploy, follow the guide [Gateway images](https://foca-plugins.readthedocs.io/en/latest/gateway-images/)
of foca-plugins: it uses these files, and also describes how to verify,
scan, sign and upgrade your image.

!!! note "Plugins of foca-plugins"

    The plugins of ELIXIR On-Cloud, e.g., `tes.routing.distance`, are
    developed in the repository foca-plugins and published to PyPI as
    single distributions (`foca-plugin-<group>-<subgroup>-<name>`, e.g.,
    `foca-plugin-tes-routing-distance` and
    `foca-plugin-generic-routing-random`) and as release trains (extras of
    the distribution `foca-plugins`, e.g., `foca-plugins[tes-routing]`). See
    its
    [documentation](https://foca-plugins.readthedocs.io/en/latest/installing/).
    The images of proTES contain the four routing plugins, the data
    placement plugin, the energy label plugin, `tes.metrics.usage` and
    `tes.cache.tasks` already (the release train
    `foca-plugins`, pinned in `pyproject.toml`, and the last four, pinned
    there directly, as the train's extras that contain them may also install
    plugins that the image doesn't contain; all with exact versions and
    hashes in the repository's `uv.lock`, from which the image build installs
    them hash-checked, as all dependencies of proTES, see
    [Dependencies](development.md#dependencies)); don't list them in
    `plugins.in`. The recipe works the same for plugins of any repository, and CI
    tests it with a test plugin (see [Testing the
    recipe](#testing-the-recipe)).

The commands below run in a directory of their own (the build context),
with Docker and the files `resolve.sh`, `download.sh`, `common.sh`,
`Dockerfile` and `Dockerfile.dockerignore` of `examples/plugin-image/` of
the proTES
repository (of the release that you build on), copied to the directory.
The proTES image has no pip and no uv: the scripts and the `Dockerfile`
mount uv, from the image pinned by digest in the `Dockerfile`, so that the
plugins are resolved for the image's Python version, platform and installed
packages, and uv never stays in an image.

## Base image

Build on a release image of proTES, by digest (see [Verifying images and
charts](operations.md#verifying-images-and-charts) to check it):

```bash
docker buildx imagetools inspect docker.io/elixircloud/protes:{{ version }}  # shows the digest
export PROTES_IMAGE=docker.io/elixircloud/protes:{{ version }}@sha256:<digest>
```

## Pinning plugins

List the plugins in `plugins.in`, as requirements: single distributions
or a release train, e.g.:

```text
foca-plugin-<group>-<subgroup>-<name>==<version>
```

Resolve them against the image:

```bash
./resolve.sh "$PROTES_IMAGE" plugins.in plugins.txt
```

`resolve.sh` runs `uv pip compile` inside the image, with the image's
installed packages as constraints, and writes the distributions that the
image lacks (the plugins and their dependencies), with their exact versions
and the hashes of their wheels, to `plugins.txt`. Options of `docker run`
follow the file names, e.g., `--env UV_DEFAULT_INDEX=<index>` for another
package index, which must also serve the dependencies of the plugins that
the image has (e.g., FOCA), as uv doesn't take them from the image. They go
to the `docker run` that resolves, so run the scripts on the image's
architecture: `--platform` doesn't work.

The constraints keep the packages of the image as they are: `resolve.sh`
fails (with uv's errors) and removes `plugins.txt` if a plugin needs other
versions of them (e.g., another FOCA version), or if a distribution can't be
found; choose plugin versions that work with those of the image.
Review `plugins.txt` and keep it, e.g., in the repository of your
deployment: it is the complete list of what the image adds. If it is empty,
the image has all the plugins already: skip the remaining steps.

## Downloading and verifying

Download the wheels:

```bash
./download.sh "$PROTES_IMAGE" plugins.txt wheels
```

`download.sh` runs pip for this one command, as uv has no download command:
a version pinned in the script, without a hash check of its own, from uv's
temporary environment, not from the image. Options of `docker run` follow
the directory, e.g., `--env PIP_INDEX_URL=<index>` for the wheels and `--env
UV_DEFAULT_INDEX=<index>` for pip itself. pip checks the hashes of
`plugins.txt`, and the image build checks them again.

Before the build, also check where the wheels come from (see [Download and
verify the
plugins](https://foca-plugins.readthedocs.io/en/latest/gateway-images/#3-download-and-verify-the-plugins);
for the attestations on PyPI, see [Verifying
distributions](https://foca-plugins.readthedocs.io/en/latest/installing/#verifying-distributions)).
Check plugins and dependencies of other projects as these document.

## Building

Build the image:

```bash
docker build --build-arg PROTES_IMAGE="$PROTES_IMAGE" \
  --tag registry.example.org/protes-plugins:{{ version }}-1 .
```

The `Dockerfile`:

```dockerfile
--8<-- "examples/plugin-image/Dockerfile"
```

The build installs the wheels of `wheels/` that `plugins.txt` lists, and
nothing else: without the package index and without further dependencies
(`--no-index --no-deps --require-hashes`). It fails if a hash differs or a
dependency of an installed distribution is missing (`uv pip check`). The image
runs as user 1000, as that of proTES. Only `plugins.txt` and `wheels/` are
sent to the build (`Dockerfile.dockerignore`), so that other files of the
directory, e.g., `.env` files, never reach it.

This builds the image locally. To push it by digest,
[scan](https://foca-plugins.readthedocs.io/en/latest/gateway-images/#5-scan)
it for known vulnerabilities and
[sign](https://foca-plugins.readthedocs.io/en/latest/gateway-images/#6-sign-and-tag)
it, follow the guide from its step [Build and
push](https://foca-plugins.readthedocs.io/en/latest/gateway-images/#4-build-and-push).
Its commands name the base image `BASE_IMAGE`, not `PROTES_IMAGE` (`export
BASE_IMAGE="$PROTES_IMAGE"`), and need the tools and the variables `IMAGE`
and `VERSION` of its section [Before you
start](https://foca-plugins.readthedocs.io/en/latest/gateway-images/#before-you-start).

## Deploying

Deploy the image and enable the plugins, e.g., in the values file of the
Helm chart (see [Configuration](deployment.md#configuration) of the
chart's README):

```yaml
protes:
  image: registry.example.org/protes-plugins@sha256:<digest>
  tag: ""
  imagePullPolicy: IfNotPresent
plugins:
  available:
    org.example.plugin:
      distribution: foca-plugin-<group>-<subgroup>-<name>
    # The distance routing plugin of the image (not enabled by default):
    # locate addresses offline with a GeoIP database that your image adds,
    # e.g., by a `COPY` of your own (see the plugin's README), and put it
    # into the pipeline, e.g., before `generic.routing.random`
    tes.routing.distance:
      distribution: foca-plugin-tes-routing-distance
      config:
        provider: offline
        database: /opt/geoip/dbip-city-lite.mmdb
```

The app refuses to start if an enabled plugin isn't installed, doesn't match
its pins (`distribution`, `version`), or doesn't support the TES API: a
wrong image fails at once, not with the first task.

Rebuild the image for every release of proTES that you deploy (see
[Upgrading](https://foca-plugins.readthedocs.io/en/latest/gateway-images/#upgrading)).
Plugins declare the FOCA versions that they support (for example,
`foca>=0.25.0,<0.26`), so resolving them against an image with another FOCA
version fails (see [Pinning plugins](#pinning-plugins)).

## Local builds

For development, the `Dockerfile` of proTES installs plugins with uv, given
as requirements in the build argument `PLUGINS` (empty by default), from the
package index and with their dependencies; Docker Compose passes the host's
`PLUGINS`:

```bash
PLUGINS="foca-plugin-<group>-<subgroup>-<name>==<version>" docker compose up --build --wait
```

Enable them in the config overlay (e.g., `config.dev.yaml`). Unlike the
dependencies of proTES, which the image build installs from the lock, these
plugins are **not** pinned by hash nor reviewed: use the recipe above for
images that you deploy. `PLUGINS` is split at spaces (write specifiers without
spaces, e.g., `name>=1.0`) and recorded in the image's history: pass
requirement specifiers only, never credentials (e.g., of a private package
index).

## Testing the recipe

The smoke test of CI (`tests/smoke/plugins.sh`, see
[Development](development.md)) builds the image of the recipe from the app's
image with a test plugin (`tests/smoke/plugin/`, which tags each new task),
pinned by hash with `resolve.sh` and downloaded with `download.sh` (the
plugin from a local directory, its dependencies from the package index, and
pip itself too), checks that a wrong hash fails the build, runs proTES with
it enabled, and checks that new tasks get its tag, and that the Celery
worker calls the plugin's hooks for [finished
stages](plugins.md#finished-stages) and [finished
tasks](plugins.md#finished-tasks).

The guide [Gateway images](https://foca-plugins.readthedocs.io/en/latest/gateway-images/)
of foca-plugins uses the files of `examples/plugin-image/`: changes of the
scripts' arguments, of the build argument `PROTES_IMAGE`, or of the names
and layout of the files need a change of the guide, too.
