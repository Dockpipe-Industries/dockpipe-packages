#!/usr/bin/env bash
# Offline contract. Operate only on copies in a disposable project.
set -euo pipefail
umask 077
assets=${1:?signed assets directory}
channel=${2:?expected signing channel}
case "$channel" in
  staging) other=production ;;
  production) other=staging ;;
  *) exit 2 ;;
esac
export DOCKPIPE_RELEASE_CHANNEL=$channel
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
# Check the producer before giving it even a disposable signing key.
producer=${R2BULK_PRODUCER_BIN:?}
[[ $producer == /* || $producer == [A-Za-z]:/* ]] || exit 1
[[ -x $producer && -f $producer && ! -L $producer ]] || exit 1
if command -v sha256sum >/dev/null; then
  actual=$(sha256sum < "$producer")
else
  actual=$(shasum -a 256 < "$producer")
fi
test "${actual%% *}" = "${R2BULK_PRODUCER_SHA256:?}"
(
  set +x
  base=$(cd "$work" && pwd -P)
  if command -v cygpath >/dev/null; then
    base=$(cygpath -am "$work")
  fi
  sign() {
    "$producer" sign "$base/message" "$base/reviewed.pem"
  }
  export R2BULK_SIGNING_KEY_PEM
  R2BULK_SIGNING_KEY_PEM=$(openssl ecparam -name prime256v1 -genkey -noout)
  "$producer" public-key | tr -d '\r' > "$work/reviewed.pem"
  printf 'offline signing check\n' > "$work/message"
  sign
  if sign; then exit 1; fi
  openssl dgst -sha256 -verify "$work/reviewed.pem" -signature "$work/message.sig" "$work/message"
  mv "$work/message.sig" "$work/original.sig"
  for curve in prime256v1 secp384r1; do
    R2BULK_SIGNING_KEY_PEM=$(openssl ecparam -name "$curve" -genkey -noout)
    if sign; then exit 1; fi
  done
  unset R2BULK_SIGNING_KEY_PEM
  if sign; then exit 1; fi
  test ! -e "$work/message.sig"
)

pins=release/r2bulk-candidates/0.2.1
mkdir -p "$work/$pins" "$work/assets"
cp "$pins/verify.sh" "$work/$pins/"
cp "$pins/staging-public.pem" "$pins/production-public.pem" "$work/$pins/"
public="$pins/$channel-public.pem"
cp "$assets/"*.inputs.json "$assets/"*.lock.json "$work/$pins/"
cp "$assets/"SHA256SUMS* "$assets/"r2bulk-installer* "$assets/"r2bulk-tests* "$work/assets/"
cd "$work"
verify() {
  bash "$pins/verify.sh" assets/r2bulk-installer* "$pins/"*.lock.json assets/r2bulk-tests*
}
reject() {
  if verify >/dev/null 2>&1; then
    echo "Accepted $1" >&2
    exit 1
  fi
}
verify
R2BULK_VERIFIER_SHA256=invalid reject "wrong verifier pin"
R2BULK_VERIFIER_BIN='' reject "missing verifier"
bash "$pins/verify.sh" assets/r2bulk-installer* "$pins/"*.lock.json
DOCKPIPE_RELEASE_CHANNEL=$other reject "signature from $channel on $other"
DOCKPIPE_RELEASE_CHANNEL=unknown reject "unknown channel"
DOCKPIPE_RELEASE_CHANNEL='' reject "missing channel"
if [[ $channel == production ]]; then
  DOCKPIPE_RELEASE_CHANNEL=stable verify
else
  DOCKPIPE_RELEASE_CHANNEL=stable reject "staging signature on stable"
fi
for file in assets/SHA256SUMS assets/SHA256SUMS.sig assets/r2bulk-* "$pins/"*.json; do
  mv "$file" original
  reject "missing $file"
  cp original "$file"
  printf changed >> "$file"
  reject "changed $file"
  mv -f original "$file"
done
mv "$pins/$other-public.pem" other-key
cp "$public" "$pins/$other-public.pem"
printf '\n' >> "$pins/$other-public.pem"
reject "duplicate pins with different whitespace"
mv -f other-key "$pins/$other-public.pem"
mv "$public" original
reject "missing key"
openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 | openssl pkey -pubout -out "$public"
reject "wrong key"
mv -f original "$public"
verify
echo 'Verified signed bootstrap and rejected missing or modified inputs'
