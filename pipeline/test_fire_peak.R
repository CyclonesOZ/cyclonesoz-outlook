# Rscript pipeline/test_fire_peak.R   (run on every pull request that touches pipeline/*.R)
# Reads the functions out of build_outlook.R without running the build: parse() alone also proves the
# whole file is still valid R.
exprs <- parse("pipeline/build_outlook.R")
for (e in exprs) if (is.call(e) && identical(e[[1]], as.name("<-")) && is.name(e[[2]]) &&
                     as.character(e[[2]]) %in% c("nz", "ffdi_hour", "fire_peak")) eval(e, globalenv())
same <- function(a, b, what) if (!identical(a, b)) stop(what, ": got ", deparse(a), ", wanted ", deparse(b))

t <- c(24, 41.6, 44.4, 30); rh <- c(60, 9.4, 7.6, 20); w <- c(5, 38, 22, 60); soil <- rep(0.05, 4)
f <- mapply(ffdi_hour, t, rh, w, soil)
same(which.max(f), 2L, "worst hour")
same(fire_peak(f, t, rh, w), list(ft=42, frh=9, fwk=38), "all three from the worst hour, not each one's own peak")
same(fire_peak(f, t, c(60, NA, 7.6, 20), w), list(ft=42, frh=NA, fwk=38), "a missing humidity stays missing, never 0")
same(fire_peak(numeric(0), t, rh, w), list(ft=NA, frh=NA, fwk=NA), "no hours")
same(class(fire_peak(f, t, c(60, NA, 7.6, 20), w)$frh), "logical", "missing is written as null, not the text NA")
cat("fire_peak: all passed\n")
