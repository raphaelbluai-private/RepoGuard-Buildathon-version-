const { exec } = require('child_process');
function run(userInput) {
  eval(userInput);
  exec('ls ' + userInput);
}
module.exports = { run };
