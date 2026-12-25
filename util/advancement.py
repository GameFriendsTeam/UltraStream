import pathlib
import random


def get_AD_path(ad_id, AD: pathlib.Path):
	if not AD.is_dir():
		if AD.is_file():
			raise OSError("Advancement path must be a directory, not a file")
		AD.mkdir(parents=True, exist_ok=True)
		return None
	if not AD.exists():
		AD.mkdir(parents=True, exist_ok=True)
		return None
	file_fullpath = AD.joinpath(ad_id)
	if file_fullpath.is_file():
		return file_fullpath
	return None


def check_ad_available(ad_id: str):
	return True


def get_random_ad(AD: pathlib.Path):
	ADs = AD.glob("*.*")
	print(ADs)
	return random.choice(ADs)