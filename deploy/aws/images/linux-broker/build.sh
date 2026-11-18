#!/usr/bin/env bash
# Bake the linux-broker AMI: Ubuntu 24.04 with git, Python, and the armature runner
# at the commit the server runs, and nothing else. Its jobs only make broker calls.
#   build.sh <git ref>
#
# The type must exist first (set-type.py type.json). Needs packer, uv, the aws CLI,
# and session-manager-plugin. Environment:
#   ARMATURE_SERVER_CONFIG  the server whose type and AWS connection to build for
#   ARMATURE                the armature CLI with the server extra (default: armature)
#   AWS_PROFILE             the aws CLI profile for the account
#   BUCKET                  the connection's artifact bucket, which hosts the wheel
#   INSTALL_ID              the connection's install id (default: prod)
#   TYPE                    the environment type (default: linux-broker)
# Prints the AMI id. Set it as the type's image with set-type.py --image.
set -euo pipefail

die() { echo "linux-broker build: $*" >&2; exit 1; }

[ $# -eq 1 ] || die "usage: $0 <git ref>"
ref="$1"
[ -n "${ARMATURE_SERVER_CONFIG:-}" ] || die "set ARMATURE_SERVER_CONFIG"
[ -n "${BUCKET:-}" ] || die "set BUCKET to the AWS connection's artifact bucket"
[ -n "${AWS_PROFILE:-}" ] || die "set AWS_PROFILE to the profile for the account"
armature="${ARMATURE:-armature}"
install_id="${INSTALL_ID:-prod}"
type_name="${TYPE:-linux-broker}"
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(git -C "$here" rev-parse --show-toplevel)"
for tool in packer uv aws session-manager-plugin jq; do
  command -v "$tool" >/dev/null || die "$tool is not installed"
done
command -v "$armature" >/dev/null || die "$armature is not installed"

# Static keys for packer, which may not read an SSO profile itself. The presigned wheel URL and the bake both
# need them to outlive the build.
creds="$(aws configure export-credentials --format env)" || die "the AWS credentials can't be exported. Sign in again (aws sso login) and rerun."
eval "$creds"
if [ -n "${AWS_CREDENTIAL_EXPIRATION:-}" ]; then
  python3 -c 'import datetime as d, sys; left = d.datetime.fromisoformat(sys.argv[1].replace("Z", "+00:00")) - d.datetime.now(d.timezone.utc); sys.exit(left < d.timedelta(hours=1))' \
    "$AWS_CREDENTIAL_EXPIRATION" || die "the credentials expire within an hour. Sign in again (aws sso login) and rerun."
fi

work="$(mktemp -d)"
key=""
cleanup() {
  [ -z "$key" ] || aws s3 rm --only-show-errors "s3://$BUCKET/$key" || echo "linux-broker build: remove s3://$BUCKET/$key by hand" >&2
  rm -rf "$work"
}
trap cleanup EXIT
sha="$(git -C "$repo" rev-parse --verify "$ref^{commit}")"
short="${sha:0:7}"

mkdir "$work/src"
git -C "$repo" archive "$sha" | tar -x -C "$work/src"
uv build --quiet --wheel --out-dir "$work/dist" "$work/src"
wheel="$(find "$work/dist" -name 'armature_agents-*-py3-none-any.whl' | head -1)"
[ -n "$wheel" ] || die "uv build made no armature wheel"
name="$(basename "$wheel")"
version="$(sed -E 's/^armature_agents-([^-]+)-.*/\1/' <<<"$name")+$short"
wheel_sha="$(shasum -a 256 "$wheel" | cut -d' ' -f1)"

# Every dependency pinned with a hash for the image's Python, so install.sh runs pip with --require-hashes.
printf 'armature-agents @ file://%s\n' "$wheel" > "$work/requirements.in"
uv pip compile --quiet --generate-hashes --no-header --no-emit-package armature-agents \
  --python-version 3.12 --python-platform x86_64-manylinux_2_39 \
  -o "$work/constraints.txt" "$work/requirements.in"

key="$install_id/images/$short/$name"
aws s3 cp --only-show-errors "$wheel" "s3://$BUCKET/$key"
url="$(aws s3 presign "s3://$BUCKET/$key" --expires-in 14400)"
jq -n --arg version "$version" --arg url "$url" --arg sha256 "$wheel_sha" \
  '[{name: "armature", $version, $url, $sha256}]' > "$work/base-installs.json"

packer init "$repo/deploy/aws/images/base.pkr.hcl" >/dev/null
"$armature" env build "$type_name" --base-installs "$work/base-installs.json" \
  --constraints "$work/constraints.txt" --var-file "$here/linux-broker.pkrvars.hcl" \
  --deploy-dir "$repo/deploy/aws" | tee "$work/packer.log"
ami="$(grep -Eo 'ami-[0-9a-f]{8,17}' "$work/packer.log" | tail -1)"
[ -n "$ami" ] || die "packer printed no AMI id"
echo "$ami"
