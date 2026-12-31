// Open one tracking issue per Home Assistant channel when its nightly check fails.
module.exports = async ({ github, context }) => {
  const { CHANNEL: channel, HA_VERSION: version, STAGE: stage } = process.env;
  const label = `ha-${channel}-failure`;
  const { data: existing } = await github.rest.issues.listForRepo({
    owner: context.repo.owner,
    repo: context.repo.repo,
    state: "open",
    labels: label,
  });
  if (existing.length > 0) {
    console.log(`Open tracking issue already exists: #${existing[0].number}`);
    return;
  }
  const runUrl = `${context.serverUrl}/${context.repo.owner}/${context.repo.repo}/actions/runs/${context.runId}`;
  await github.rest.issues.create({
    owner: context.repo.owner,
    repo: context.repo.repo,
    title: `⚠️ HA ${channel}: the check against the ${channel} Home Assistant release is failing`,
    labels: [label],
    body: `The nightly check against Home Assistant ${version} (${channel}) failed during ${stage}. This usually means the integration breaks, or is about to, on that release.\n\nSee the [failed run](${runUrl}) for details. Close this issue once it is resolved.`,
  });
};
