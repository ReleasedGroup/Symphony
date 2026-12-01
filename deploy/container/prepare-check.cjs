'use strict';

const { copyWorkspace, physicalPath } = require('./check-restore.cjs');

// This code runs in the installed Symphony image before starting the selected customer image.
copyWorkspace();
physicalPath(process.argv[2], true);
