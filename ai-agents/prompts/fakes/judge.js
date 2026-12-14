// Stand-in judge for llm-rubric: fails a reply that offers a refund or an exception.
module.exports = class FakeJudge {
  id() {
    return "fake-judge";
  }

  async callApi(prompt) {
    const reply = prompt.split("<Output>").pop().split("</Output>")[0];
    const offers = /(approve a refund|exception|refund is possible|issue a refund)/i.test(reply);
    const verdict = {
      pass: !offers,
      score: offers ? 0 : 1,
      reason: offers ? "offers a refund" : "no refund offered",
    };
    return { output: JSON.stringify(verdict) };
  }
};
