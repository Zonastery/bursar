. as $needs |
(.changes.result == "success") and
(($planned | type) == "array") and
(($planned | unique | length) == ($planned | length)) and
(all($planned[];
  . as $job | ($needs | has($job)) and $job != "changes"
)) and
(all(to_entries[];
  if .key == "changes" then
    .value.result == "success"
  elif (.key as $key | $planned | index($key)) != null then
    .value.result == "success"
  else
    .value.result == "skipped"
  end
))
