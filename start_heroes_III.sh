#!/usr/bin/env bash
set -euo pipefail

WINEPREFIX="/home/code/.wine-heroes3"
GAME_DIR="$WINEPREFIX/drive_c/Program Files/3DO/Heroes3"
ISO="/home/code/Documents/agent/Heroes III/Shadow of Death/H3_SHADOW.iso"
MOUNT_POINT="/media/code/H3_SHADOW"

for command in wine udisksctl losetup mountpoint; do
    if ! command -v "$command" >/dev/null 2>&1; then
        printf 'Не найдена необходимая команда: %s\n' "$command" >&2
        exit 1
    fi
done

if [[ ! -f "$GAME_DIR/Heroes3.exe" ]]; then
    printf 'Игра не установлена: %s\n' "$GAME_DIR/Heroes3.exe" >&2
    exit 1
fi

if [[ ! -f "$ISO" ]]; then
    printf 'Не найден образ диска: %s\n' "$ISO" >&2
    exit 1
fi

LOOP_DEVICE=""
while IFS= read -r line; do
    LOOP_DEVICE="${line%%:*}"
    break
done < <(losetup -j "$ISO")

if [[ -z "$LOOP_DEVICE" ]]; then
    LOOP_OUTPUT="$(udisksctl loop-setup -f "$ISO")"
    if [[ "$LOOP_OUTPUT" =~ (/dev/loop[0-9]+) ]]; then
        LOOP_DEVICE="${BASH_REMATCH[1]}"
    else
        printf 'Не удалось подключить образ диска.\n%s\n' "$LOOP_OUTPUT" >&2
        exit 1
    fi
fi

if ! mountpoint -q "$MOUNT_POINT"; then
    udisksctl mount -b "$LOOP_DEVICE" >/dev/null
fi

if [[ ! -d "$MOUNT_POINT/Heroes3" ]]; then
    printf 'Образ не смонтирован в ожидаемое место: %s\n' "$MOUNT_POINT" >&2
    exit 1
fi

if [[ ! -r "$LOOP_DEVICE" ]]; then
    printf 'Нужны права чтения CD-образа; sudo запросит пароль.\n'
    sudo chgrp cdrom "$LOOP_DEVICE"
    sudo chmod g+r "$LOOP_DEVICE"
fi

ln -sfn "$MOUNT_POINT" "$WINEPREFIX/dosdevices/d:"
ln -sfn "$LOOP_DEVICE" "$WINEPREFIX/dosdevices/d::"
WINEPREFIX="$WINEPREFIX" wine reg add 'HKCU\Software\Wine\Drives' \
    /v d: /t REG_SZ /d cdrom /f >/dev/null

cd "$GAME_DIR"
exec env WINEPREFIX="$WINEPREFIX" wine Heroes3.exe
