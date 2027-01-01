// Open one tracking issue per Home Assistant channel when its nightly check fails.
async function ensureLabel(issues, repo, name) {
  try {
    await issues.getLabel({ ...repo, name });
  } catch (error) {
    if (error.status !== 404) throw error;
    try {
      await issues.createLabel({
        ...repo, name, color: "D93F0B",
        description: "Home Assistant release compatibility failure",
      });
    } catch (creationError) {
      // A maintainer may have created the label concurrently.
      if (creationError.status !== 422) throw creationError;
      await issues.getLabel({ ...repo, name });
    }
  }
}

// The workflow uses the repository GITHUB_TOKEN, not an arbitrary bot or user.
function isReceipt(entry, marker) {
  return entry.user?.id === 41898282
    && entry.user?.login === "github-actions[bot]"
    && entry.created_at && entry.created_at === entry.updated_at
    && entry.body?.split("\n", 1)[0] === marker;
}

async function recordOnOpenIssue(github, repo, number, marker, body) {
  const issues = github.rest.issues;
  const params = { ...repo, issue_number: number };
  const initial = (await issues.get(params)).data;
  if (initial.state !== "open") return false;
  const comments = await github.paginate(issues.listComments, params);
  const current = (await issues.get(params)).data;
  if (current.state !== "open") return false;
  if (!isReceipt(current, marker) && !comments.some(comment => isReceipt(comment, marker))) {
    await issues.createComment({ ...params, body });
  }
  return (await issues.get(params)).data.state === "open";
}

module.exports = async function reportHaFailure({ github, context }) {
  const { CHANNEL: channel, HA_VERSION: version, STAGE: stage } = process.env;
  const repo = context.repo;
  const issues = github.rest.issues;
  const label = `ha-${channel}-failure`;
  await ensureLabel(issues, repo, label);
  const runUrl = `${context.serverUrl}/${repo.owner}/${repo.repo}/actions/runs/${context.runId}`;
  const marker = `<!-- ha-failure:${version}:${stage} -->`;
  const body = `${marker}\nThe check against Home Assistant ${version} (${channel}) failed during ${stage}.\n\nSee the [failed run](${runUrl}) for details. Investigate whether the failure is an integration compatibility or dependency/infrastructure problem.`;
  // A maintainer can close an issue even while the reporting jobs are serialized.
  // Never reopen a closed issue; try another open issue, bounded to avoid loops.
  for (let attempt = 0; attempt < 3; attempt++) {
    const existing = (await github.paginate(issues.listForRepo, {
      ...repo, state: "open", labels: label,
    })).find(issue => !issue.pull_request);
    if (existing) {
      if (await recordOnOpenIssue(github, repo, existing.number, marker, body)) return;
    } else {
      const created = (await issues.create({
        ...repo,
        title: `⚠️ HA ${channel}: the check against the ${channel} Home Assistant release is failing`,
        labels: [label],
        body: `${body}\n\nClose this issue once it is resolved.`,
      })).data;
      if ((await issues.get({ ...repo, issue_number: created.number })).data.state === "open") return;
    }
  }
  throw new Error("Could not retain an open Home Assistant failure tracking issue.");
};
