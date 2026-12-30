#!/usr/bin/env bash
# Applies or shows the backup bucket's Object Lock retention and lifecycle rules from
# infra/backup/bucket/. Hetzner allows the lock, and the versioning it brings, only when the
# bucket is created, by hand in its console.
#
#   AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... scripts/ops/backup_bucket.sh apply|show <bucket> <region>
#
# <region> is the Hetzner location: fsn1, nbg1 or hel1.
set -euo pipefail

AWS_CLI_IMAGE="amazon/aws-cli:2.38.1"
config_dir="$(cd "$(dirname "$0")/../../infra/backup/bucket" && pwd)"

usage() {
    echo "Usage: $0 apply|show <bucket> <region>" >&2
    exit 2
}

[ "$#" -eq 3 ] || usage
command="$1"
bucket="$2"
region="$3"
case "$region" in
    fsn1 | nbg1 | hel1) ;;
    *) usage ;;
esac
: "${AWS_ACCESS_KEY_ID:?AWS_ACCESS_KEY_ID must be set}"
: "${AWS_SECRET_ACCESS_KEY:?AWS_SECRET_ACCESS_KEY must be set}"

aws() {
    # The keys pass by name, so no command line shows them. S3-compatible storage refuses
    # aws-cli's default checksums.
    docker run --rm \
        -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY \
        -e AWS_DEFAULT_REGION="$region" \
        -e AWS_REQUEST_CHECKSUM_CALCULATION=when_required \
        -e AWS_RESPONSE_CHECKSUM_VALIDATION=when_required \
        -v "$config_dir:/config:ro" \
        "$AWS_CLI_IMAGE" \
        --endpoint-url "https://$region.your-objectstorage.com" \
        s3api "$@"
}

case "$command" in
    apply)
        aws put-object-lock-configuration --bucket "$bucket" \
            --object-lock-configuration file:///config/object-lock.json
        aws put-bucket-lifecycle-configuration --bucket "$bucket" \
            --lifecycle-configuration file:///config/lifecycle.json
        echo "Applied object lock and lifecycle to $bucket"
        ;;
    show)
        echo "versioning:"
        aws get-bucket-versioning --bucket "$bucket"
        echo "object lock:"
        aws get-object-lock-configuration --bucket "$bucket"
        echo "lifecycle:"
        # aws-cli crashes on Hetzner's answer for a bucket without a lifecycle; any other error is
        # a real one.
        if lifecycle="$(aws get-bucket-lifecycle-configuration --bucket "$bucket" 2>&1)"; then
            printf '%s\n' "$lifecycle"
        elif [[ "$lifecycle" == *NoneType* ]]; then
            echo "no lifecycle, or one aws-cli cannot read: check the bucket in the Hetzner console"
        else
            printf '%s\n' "$lifecycle" >&2
            exit 1
        fi
        ;;
    *)
        usage
        ;;
esac
