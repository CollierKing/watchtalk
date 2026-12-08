#!/bin/sh
# MARK: - TestFlight upload with an App Store Connect API key
# Archives the WatchTalk scheme and uploads it to App Store Connect with an API
# key, so no Apple Account has to be signed in under Xcode > Settings >
# Accounts. Automatic signing creates or updates the distribution
# certificate and profiles through the same key.
#
#   scripts/testflight-upload.sh [--archive PATH] [--archive-only] [--version X.Y.Z]
#
#   --archive PATH    upload an existing .xcarchive instead of archiving
#   --archive-only    archive without uploading (uses the key when it is set
#                     up, otherwise the Xcode account)
#   --version X.Y.Z   fail before uploading unless the archive has this version
#
# The key stays outside the repository:
#
#   ~/.appstoreconnect/private_keys/AuthKey_<KEY_ID>.p8   (mode 600)
#   ~/.appstoreconnect/asc.env                           ASC_KEY_ID=..., ASC_ISSUER_ID=...
#
# ASC_KEY_ID, ASC_ISSUER_ID and ASC_KEY_PATH in the environment override the
# file. Archives and export logs go to build/testflight/ (git-ignored).

set -eu

usage() {
    echo "usage: $0 [--archive PATH] [--archive-only] [--version X.Y.Z]" >&2
    exit 2
}

fail() {
    echo "error: $*" >&2
    exit 1
}

# MARK: - Arguments

archive=""
archive_only=0
expect_version=""
while [ $# -gt 0 ]; do
    case $1 in
        --archive) [ $# -ge 2 ] || usage; archive=$2; shift 2 ;;
        --archive-only) archive_only=1; shift ;;
        --version) [ $# -ge 2 ] || usage; expect_version=$2; shift 2 ;;
        *) usage ;;
    esac
done
[ -n "${archive}" ] && [ "${archive_only}" = 1 ] && usage

repo=$(cd "$(dirname "$0")/.." && pwd)
project=WatchTalk.xcodeproj
scheme=WatchTalk
destination=generic/platform=watchOS
app_dir=${repo}
export_options=${app_dir}/Config/ExportOptions.plist
[ -f "${export_options}" ] || fail "missing ${export_options}"

# MARK: - API key

asc_env=${HOME}/.appstoreconnect/asc.env
if [ -f "${asc_env}" ]; then
    file_key_id=$(sed -n 's/^ASC_KEY_ID=//p' "${asc_env}" | tr -d '"' | tail -1)
    file_issuer_id=$(sed -n 's/^ASC_ISSUER_ID=//p' "${asc_env}" | tr -d '"' | tail -1)
fi
key_id=${ASC_KEY_ID:-${file_key_id:-}}
issuer_id=${ASC_ISSUER_ID:-${file_issuer_id:-}}
key_path=${ASC_KEY_PATH:-${HOME}/.appstoreconnect/private_keys/AuthKey_${key_id}.p8}

key_problem=""
if [ -z "${key_id}" ] || [ -z "${issuer_id}" ]; then
    key_problem="ASC_KEY_ID and ASC_ISSUER_ID are not set (environment or ${asc_env})"
elif [ ! -f "${key_path}" ]; then
    key_problem="no key file at ${key_path}"
fi

auth=""
if [ -z "${key_problem}" ]; then
    auth="-authenticationKeyPath ${key_path} -authenticationKeyID ${key_id} -authenticationKeyIssuerID ${issuer_id}"
elif [ "${archive_only}" = 0 ]; then
    fail "${key_problem}. Create a Team key in App Store Connect (Users and Access > Integrations > App Store Connect API); see README.md."
else
    echo "note: ${key_problem}; archiving with the Xcode account" >&2
fi

# MARK: - Archive

out=${repo}/build/testflight
mkdir -p "${out}"
stamp=$(date +%Y%m%d-%H%M%S)

if [ -z "${archive}" ]; then
    [ -f "${app_dir}/Config/Signing.local.xcconfig" ] \
        || fail "missing Config/Signing.local.xcconfig (copy the .example and set the team and bundle ID prefix)"
    if [ -f "${app_dir}/Config/Server.local.xcconfig" ]; then
        echo "Server.local.xcconfig present: the build carries the server URL and token"
    else
        echo "Server.local.xcconfig absent: the build carries no server"
    fi
    archive=${out}/${scheme}-${stamp}.xcarchive
    # The build number is the commit count, for every target, so it
    # rises with each commit and no one edits it.
    build_number=$(git -C "${repo}" rev-list --count HEAD) || fail "the build number needs git history"
    # shellcheck disable=SC2086 # ${auth} is a list of flags
    xcodebuild archive -quiet \
        -project "${app_dir}/${project}" -scheme "${scheme}" \
        -destination "${destination}" -archivePath "${archive}" \
        -allowProvisioningUpdates ${auth} \
        CURRENT_PROJECT_VERSION="${build_number}"
fi
[ -f "${archive}/Info.plist" ] || fail "not an archive: ${archive}"

version=$(/usr/libexec/PlistBuddy -c 'Print :ApplicationProperties:CFBundleShortVersionString' "${archive}/Info.plist")
build=$(/usr/libexec/PlistBuddy -c 'Print :ApplicationProperties:CFBundleVersion' "${archive}/Info.plist")
echo "Archive: ${archive}"
echo "${scheme} ${version} (${build})"
if [ -n "${expect_version}" ] && [ "${version}" != "${expect_version}" ]; then
    fail "the archive is version ${version}, expected ${expect_version}"
fi
[ "${archive_only}" = 1 ] && exit 0

# MARK: - Export and upload

export_path=${out}/${scheme}-${version}-${build}-${stamp}-export
# shellcheck disable=SC2086
if ! xcodebuild -exportArchive -archivePath "${archive}" \
    -exportOptionsPlist "${export_options}" -exportPath "${export_path}" \
    -allowProvisioningUpdates ${auth}; then
    fail "upload of ${scheme} ${version} (${build}) failed. A build number App Store Connect already has is rejected: it is the commit count, so commit and archive again."
fi
echo "Uploaded ${scheme} ${version} (${build}) to App Store Connect. It appears in TestFlight once processing finishes."
