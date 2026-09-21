# Building and publishing the dasbar image

The image is published to the Gitea container registry, and that is where the ZFS server (and Arcane) pull it from:

```
git.bippythefrog.com/arhoades/dasbar
```

Arcane pulls images and never builds them, so **after any code change the image has to be rebuilt and pushed before redeploying anything that uses it.** The deployed image is a snapshot of the code at build time.

## One-time setup

1. **Create an access token.** In Gitea: Settings, Applications, generate a token with the `write:package` scope. (Add `read:package` if you'll reuse it to pull.)
2. **Log in to the registry** on the machine you build from:

   ```
   docker login git.bippythefrog.com
   ```

   Use your Gitea username and the token as the password. Docker stores the credential in `~/.docker/config.json`, which is only base64-encoded unless you use a credential helper, so treat that file as a secret.

## Build and push

Run from the repo root, on a clean checkout of what you want to publish. The image is built from the working tree, uncommitted changes included, so commit first if you want the tag to describe what's inside.

```
IMAGE=git.bippythefrog.com/arhoades/dasbar
TAG=$(git rev-parse --short HEAD)

docker build -t $IMAGE:latest -t $IMAGE:$TAG .
docker push --all-tags $IMAGE
```

- `latest` is what the compose files reference, so pushing it is what makes a change live.
- The commit tag (`$TAG`) records exactly which code an image contains and gives you something to roll back to. It is optional but cheap.
- The owner in the image name must be lowercase.

Run the tests before publishing:

```
pip install -e '.[dev]'
pytest
```

### Check the result

```
docker run --rm $IMAGE:latest --version
docker inspect --format '{{index .RepoDigests 0}}' $IMAGE:latest
```

The first prints the dasbar version, so it confirms the image starts. The second prints the pushed digest, which you can compare with what Gitea shows under the package's page.

## Deploy the new image

1. In Arcane, redeploy the projects that use the image (currently `dasbar-test-runner`). Arcane may not re-pull an existing `latest` tag on its own. If the old code is still running, pull it manually on the server (`docker pull $IMAGE:latest`) and redeploy.
2. If the package is private, Arcane needs registry credentials for `git.bippythefrog.com` in its registry settings, or the pull fails with `denied`.

To make deploys deterministic, reference the commit tag instead of `latest` in the compose file (`image: ...:abc1234`). Every change then needs a compose edit to roll out, which is the trade-off for knowing exactly what is running.

## What the build does

The [Dockerfile](../Dockerfile) is a two-stage build on `python:3.11-slim`:

- **builder:** `pip install`s dasbar and its dependencies into an isolated prefix.
- **runtime:** installs `zfsutils-linux` (the `zfs` CLI dasbar shells out to), then copies the installed package over. `zfsutils-linux` lives in Debian's `contrib` component, so the Dockerfile enables it first.

`.dockerignore` keeps the tests, test fixtures, docs and other `*.md` files out of the build context, so editing them doesn't invalidate the cache or change the image.

The image's entrypoint is `dasbar`, so `docker run $IMAGE <command>` runs a dasbar command. The test runner overrides the entrypoint to keep the container idle so you can shell into it.

## Building locally without pushing

```
docker build -t dasbar:latest .
```

The base [docker-compose.yml](../docker-compose.yml) builds this same image itself (`docker compose build`), which is convenient on a development machine and never touches the registry.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `denied` or `unauthorized` on push | Not logged in, the token lacks `write:package`, or the owner in the image name doesn't match your Gitea user (it must be lowercase). Run `docker login git.bippythefrog.com` again |
| `denied` on pull from the server or Arcane | The package is private and that machine has no credentials. Add registry credentials for `git.bippythefrog.com` in Arcane, or run `docker login` on the server |
| `http: server gave HTTP response to HTTPS client` | The registry is being reached over plain HTTP. Put Gitea behind HTTPS, or add the host to `insecure-registries` in the Docker daemon's `daemon.json` and restart Docker |
| Push fails with `413` | A reverse proxy in front of Gitea is limiting upload size (nginx: raise `client_max_body_size`) |
| `Package 'zfsutils-linux' has no installation candidate` | The `contrib` component isn't enabled. The Dockerfile handles this, so this appears only if the base image's apt sources layout changed; see the `RUN` step before `apt-get install` |
| `buildx Docker CLI plugin not found` warning | Harmless: Docker falls back to the classic builder. Installing the buildx plugin silences it |
| Server still runs old behavior after a push | The tag wasn't re-pulled. `docker pull` it on the server and redeploy |
