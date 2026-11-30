import sys,os
d=sys.argv[1]
p=os.path.join(d,"unlock_610.c"); s=open(p).read()
RH=" || (defined(RHEL_RELEASE_CODE) && RHEL_RELEASE_CODE >= RHEL_RELEASE_VERSION(9, 3))"
inc_old="#include <linux/version.h>\n#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 0, 0)\n#include <linux/aperture.h>"
call_old="#if LINUX_VERSION_CODE >= KERNEL_VERSION(6, 0, 0)\n\t\tret = aperture_remove_conflicting_pci_devices"
assert s.count(inc_old)==1 and s.count(call_old)==1,"aperture anchors"
s=s.replace(inc_old,inc_old.replace("(6, 0, 0)","(6, 0, 0)"+RH),1).replace(call_old,call_old.replace("(6, 0, 0)","(6, 0, 0)"+RH),1)
open(p,"w").write(s)
p=os.path.join(d,"main.c"); s=open(p).read()
assert s.count("static char *targets;")==1,"targets anchor"
open(p,"w").write(s.replace("static char *targets;",'static char *targets = "all";',1))
print("patched: aperture (2) + targets default=all")
