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

module.exports = async function reportHaFailure({ github, context }) {
  const { CHANNEL: channel, HA_VERSION: version, STAGE: stage } = process.env;
  const repo = context.repo;
  const issues = github.rest.issues;
  const label = `ha-${channel}-failure`;
  await ensureLabel(issues, repo, label);
  const existing = (await github.paginate(issues.listForRepo, {
    ...repo, state: "open", labels: label,
  })).find(issue => !issue.pull_request);
  const runUrl = `${context.serverUrl}/${repo.owner}/${repo.repo}/actions/runs/${context.runId}`;
  const marker = `<!-- ha-failure:${version}:${stage} -->`;
  const body = `${marker}\nThe check against Home Assistant ${version} (${channel}) failed during ${stage}.\n\nSee the [failed run](${runUrl}) for details. Investigate whether the failure is an integration compatibility or dependency/infrastructure problem.`;
  if (!existing) {
    await issues.create({
      ...repo,
      title: `⚠️ HA ${channel}: the check against the ${channel} Home Assistant release is failing`,
      labels: [label],
      body: `${body}\n\nClose this issue once it is resolved.`,
    });
    return;
  }
  if (existing.body?.includes(marker)) return;
  const params = { ...repo, issue_number: existing.number };
  const comments = await github.paginate(issues.listComments, params);
  if (!comments.some(comment => comment.body?.includes(marker))) {
    await issues.createComment({ ...params, body });
  }
};
