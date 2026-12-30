echo "arg=$1 table=$TABLE leaked=${SLT_INFRA_OWNERSHIP:-none} cwd=$(basename "$PWD")"
echo "pw $DB_PASSWORD"
exit "${CODE:-0}"
