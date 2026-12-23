set -x

# Create hostedtoolcache directory for GitHub Actions (required by setup-ruby, setup-python, etc.)
sudo mkdir -p /opt/hostedtoolcache
sudo chown ubuntu:ubuntu /opt/hostedtoolcache

echo "Install runner"
cd /home/ubuntu

# GitHub Actions Runner - update version and checksum when upgrading
# https://github.com/actions/runner/releases
# Both can be overridden with the config.actions_runner option
ACTIONS_RUNNER_VERSION="${ACTIONS_RUNNER_VERSION:-2.339.1}"
ACTIONS_RUNNER_SHA256="${ACTIONS_RUNNER_SHA256:-e281e58381a03c67a5f4387b0323ac57c879e24872a46e14570b1ef0690f49d0}"

ACTIONS_RUNNER_ARCH="arm64"
ACTIONS_RUNNER_FILE="actions-runner-linux-${ACTIONS_RUNNER_ARCH}-${ACTIONS_RUNNER_VERSION}.tar.gz"
ACTIONS_RUNNER_URL="https://github.com/actions/runner/releases/download/v${ACTIONS_RUNNER_VERSION}/${ACTIONS_RUNNER_FILE}"
CACHE_DIR="${CACHE_DIR:-/mnt/cache}"
CACHE_DIR_GITHUB="${CACHE_DIR}/github"

download_and_verify() {
    echo "Downloading actions runner package from GitHub..."
    curl -o "${ACTIONS_RUNNER_FILE}" -L "${ACTIONS_RUNNER_URL}"
    echo "${ACTIONS_RUNNER_SHA256}  ${ACTIONS_RUNNER_FILE}" | shasum -a 256 -c || {
        echo "Checksum verification failed for ${ACTIONS_RUNNER_FILE}, aborting"
        exit 1
    }
}

# Try to use cache volume if available
if [ -d "${CACHE_DIR}" ]; then
    if [ -f "${CACHE_DIR_GITHUB}/${ACTIONS_RUNNER_FILE}" ]; then
        echo "Found runner package in cache, verifying checksum..."
        if echo "${ACTIONS_RUNNER_SHA256}  ${CACHE_DIR_GITHUB}/${ACTIONS_RUNNER_FILE}" | shasum -a 256 -c; then
            echo "Checksum verified, copying from cache..."
            cp "${CACHE_DIR_GITHUB}/${ACTIONS_RUNNER_FILE}" .
        else
            echo "Cache file checksum mismatch"
            download_and_verify
            # Save to cache for future use
            mkdir -p "${CACHE_DIR_GITHUB}"
            cp "${ACTIONS_RUNNER_FILE}" "${CACHE_DIR_GITHUB}/"
        fi
    else
        echo "Runner package not found in cache"
        download_and_verify
        # Save to cache for future use
        mkdir -p "${CACHE_DIR_GITHUB}"
        cp "${ACTIONS_RUNNER_FILE}" "${CACHE_DIR_GITHUB}/"
    fi
else
    echo "Cache directory not available, downloading directly..."
    download_and_verify
fi

tar xzf "./${ACTIONS_RUNNER_FILE}"

echo "Configure runner"
# Use SERVER_NAME if provided (required for recycle_without_rebuild), fall back to hostname
RUNNER_NAME="${SERVER_NAME:-$(hostname)}-${SERVER_TYPE_NAME}-${SERVER_LOCATION_NAME}"
./config.sh --unattended --replace --url https://github.com/${GITHUB_REPOSITORY} --token ${GITHUB_RUNNER_TOKEN} --name "${RUNNER_NAME}" --runnergroup "${GITHUB_RUNNER_GROUP}" --labels "${GITHUB_RUNNER_LABELS}" --work _work --ephemeral

echo "Start runner"
bash -c "screen -d -m bash -c './run.sh; sudo poweroff'"
