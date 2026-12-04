#!/bin/sh
set -eu
printf '%s\n' '新增第一張信用卡。每個欄位皆隱藏輸入，輸入後按 Return。' \
    '請在每個提示出現後輸入該欄位，可用 Control-C 取消。' \
    '若 macOS 鑰匙圈要求授權，請在系統視窗選「允許」一次。'
exec "${0%/*}/native-security" vault-create
