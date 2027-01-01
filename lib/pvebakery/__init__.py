"""pvebakery: an image pipeline for Proxmox VE, on EC2 Image Builder's model (components, recipes, pipelines,
distribution, launch templates).

The entry, bin/pvebakery, puts lib/ on sys.path and runs cli.main(); cli's docstring is the usage. Standard library
and PyYAML only. The modules, lowest first:

    parentdefs    the built-in parent images, one descriptor each, and their security indexes
    pgpkey        an OpenPGP key checked against its pinned fingerprint, with no gpg (install.sh --with-op, and the
                  parents' keyrings: upstream.verify_signed)
    config        the site config (pvebakery.yaml) and the constants made from it
    times         the times the pipeline writes and reads (UTC with a Z)
    common        notifications, JSON state files, small helpers
    sshkeys       the SSH key types a launch template can name, and a public key checked to be one
    cluster       the cluster's shared state files changed by one process at a time, and run.json, the running jobs
    pve           the cluster's commands: pvesh and its tasks, nodes, storage, root SSH to another node
    recycle       the recycle bin: pruned images held for lifecycle.recycleDays before they're deleted
    nodeinstall   install-nodes: this node's release onto the cluster's other nodes
    siteinit      init: the site config and an example tree, a first setup after install
    releases      release skew: a node on another pvebakery release than the runner's
    schema        the tree loaded and checked
    upstream      the dependency sources a recipe resolves
    parents       the parent image cache on every node
    owner         which build made an instance or a staging directory: written on it, read back
    instance      a build instance (a VM or a container) and the scripts it runs
    pipeline      one pipeline's build: build, test, publish; the state and back-offs
    integrity     security fixes, the integrity baseline, the CVE scan, the reset measurement
    distribution  every published image on every node, and the lifecycle
    storage       the pipeline's own datasets and Proxmox storage on every node
    jobs          the runner, the build and library locks, which job may run beside which
    cleanup       what a cut-off build left, told from a running build's, and removed
    room          what a build reserves beside another: disk space, memory, a VMID, its parent's download
    waiting       the line of jobs waiting for a lock
    units         the systemd units pvebakery runs as, written for the site (pvebakery units)
    secretsrc     a launch template's secrets, read before its guest changes
    sourcesetup   setting up a secret source: set-credential and check
    guest         a launch template's guest: made, health-checked, swapped, rolled back
    secretprints  keyed fingerprints of a guest's secrets, and the secret drift a refresh applies
    configdrift   a guest's config against its launch template's
    containers    a same-identity container's refresh and an LXC template's first launch
    recovery      a same-identity swap that failed or was cut short
    resize        a running container's cores, memory, swap and CPU weight set in place
    idlecheck     a launch template's idleCheck: a busy guest's refresh waits for its next window
    twoslots      a two-slots swap's handovers: a key read back, a data volume
    pool          a warm pool's refresh
    launch        launch templates' refreshes
    schedule      the timers' runs: daily and the weekly summary
    dryrun        what each pipeline would build and why
    purge         purge: pvebakery's storage, datasets and state removed, once it's no longer wanted
    cli           the commands
"""
# The entry's sys.argv when it runs as a program, set before any other module is imported: config reads --config from
# it at import, and exits 2 on a bad config. None when the modules are imported (the tests): config raises instead.
ARGV = None
