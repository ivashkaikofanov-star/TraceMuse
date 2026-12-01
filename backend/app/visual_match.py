"""Local verification of geometric copies of an already located image."""

from functools import cached_property
from io import BytesIO

import cv2
import numpy as np
from PIL import Image, ImageCms, ImageOps


def normalized(image):
    """Use the displayed orientation and convert tagged images to sRGB."""
    view = ImageOps.exif_transpose(image)
    if view.mode == 'P' and 'transparency' in view.info:
        view = view.convert('RGBA')
    profile = view.info.get('icc_profile')
    if profile and len(profile) <= 1_000_000 and view.mode in {'RGB', 'CMYK', 'L'}:
        try:
            return ImageCms.profileToProfile(view, BytesIO(profile), ImageCms.createProfile('sRGB'), outputMode='RGB')
        except (OSError, ValueError, ImageCms.PyCMSError):
            pass
    return view


class Geometry:
    def __init__(self, picture):
        view = picture.convert('RGB')
        view.thumbnail((540, 540), Image.Resampling.LANCZOS)
        self.rgb = np.asarray(view)

    @cached_property
    def features(self):
        gray = cv2.cvtColor(self.rgb, cv2.COLOR_RGB2GRAY)
        return cv2.SIFT_create(nfeatures=650).detectAndCompute(gray, None)


def same_crop(left, right):
    points_left, descriptors_left = left.features
    points_right, descriptors_right = right.features
    if descriptors_left is None or descriptors_right is None or min(len(points_left), len(points_right)) < 16:
        return False
    pairs = cv2.BFMatcher(cv2.NORM_L2).knnMatch(descriptors_left, descriptors_right, k=2)
    good = [(pair[0].queryIdx, pair[0].trainIdx) for pair in pairs
            if len(pair) == 2 and pair[0].distance < 0.73 * pair[1].distance]
    if len(good) < 16 or len({index for _, index in good}) < 16:
        return False
    before = np.float32([points_left[a].pt for a, _ in good])
    after = np.float32([points_right[b].pt for _, b in good])
    matrix, mask = cv2.estimateAffinePartial2D(before, after, ransacReprojThreshold=2.6,
                                              maxIters=1000, confidence=0.995)
    if matrix is None or mask is None:
        return False
    inliers = mask.ravel().astype(bool)
    if inliers.sum() < 16 or inliers.mean() < 0.72:
        return False
    height, width = right.rgb.shape[:2]
    span = np.ptp(after[inliers], axis=0)
    if span[0] < 0.18 * width or span[1] < 0.18 * height:
        return False
    scale_squared = float(np.linalg.det(matrix[:, :2]))
    if not 0.12 <= scale_squared <= 8:
        return False
    overlap = cv2.warpAffine(np.full(left.rgb.shape[:2], 255, np.uint8), matrix, (width, height))
    overlap = cv2.erode(overlap, np.ones((5, 5), np.uint8))
    covered = cv2.countNonZero(overlap)
    coverage = covered / (width * height)
    left_coverage = covered / (left.rgb.shape[0] * left.rgb.shape[1] * scale_squared)
    if min(coverage, left_coverage) < 0.20 or max(coverage, left_coverage) < 0.72:
        return False
    aligned = cv2.warpAffine(left.rgb, matrix, (width, height))
    # Geometry alone can match a logo, caption or border inside a different
    # picture. Require the photographed content in the overlap to agree.
    error = cv2.absdiff(cv2.GaussianBlur(aligned, (5, 5), 0), cv2.GaussianBlur(right.rgb, (5, 5), 0))
    return sum(cv2.mean(error, mask=overlap)[:3]) / 3 <= 11
