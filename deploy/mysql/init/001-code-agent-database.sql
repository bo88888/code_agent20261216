CREATE DATABASE IF NOT EXISTS `code_agent`
    CHARACTER SET utf8mb4
    COLLATE utf8mb4_unicode_ci;

CREATE USER IF NOT EXISTS 'code_agent'@'%'
    IDENTIFIED WITH mysql_native_password BY 'CodeAgent_123';

ALTER USER 'code_agent'@'%'
    IDENTIFIED WITH mysql_native_password BY 'CodeAgent_123';

GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX
    ON `code_agent`.* TO 'code_agent'@'%';

FLUSH PRIVILEGES;

USE `code_agent`;

CREATE TABLE IF NOT EXISTS `target_prior` (
    `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `targetName` VARCHAR(128) NOT NULL,
    `center_Lon` DOUBLE NOT NULL,
    `center_Lat` DOUBLE NOT NULL,
    `confidence` DOUBLE DEFAULT NULL,
    `source` VARCHAR(255) DEFAULT NULL,
    `payloadType` VARCHAR(64) DEFAULT NULL,
    `slicePath` TEXT DEFAULT NULL,
    `width` DOUBLE DEFAULT NULL,
    `length` DOUBLE DEFAULT NULL,
    `leftTopX` DOUBLE DEFAULT NULL,
    `leftTopY` DOUBLE DEFAULT NULL,
    `leftBotX` DOUBLE DEFAULT NULL,
    `leftBotY` DOUBLE DEFAULT NULL,
    `rightTopX` DOUBLE DEFAULT NULL,
    `rightTopY` DOUBLE DEFAULT NULL,
    `rightBotX` DOUBLE DEFAULT NULL,
    `rightBotY` DOUBLE DEFAULT NULL,
    `center_x` DOUBLE DEFAULT NULL,
    `center_y` DOUBLE DEFAULT NULL,
    `leftTopLon` DOUBLE DEFAULT NULL,
    `leftTopLat` DOUBLE DEFAULT NULL,
    `leftBotLon` DOUBLE DEFAULT NULL,
    `leftBotLat` DOUBLE DEFAULT NULL,
    `rightTopLon` DOUBLE DEFAULT NULL,
    `rightTopYLat` DOUBLE DEFAULT NULL,
    `rightBotXLon` DOUBLE DEFAULT NULL,
    `rightBotYLat` DOUBLE DEFAULT NULL,
    `angle_deg` DOUBLE DEFAULT NULL,
    `created_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    `updated_at` TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (`id`),
    INDEX `idx_target_prior_location` (`center_Lon`, `center_Lat`),
    INDEX `idx_target_prior_type_location`
        (`targetName`, `center_Lon`, `center_Lat`),
    INDEX `idx_target_prior_source` (`source`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `target_situation_track` (
    `target_id` BIGINT UNSIGNED NOT NULL,
    `target_type` VARCHAR(64) NOT NULL,
    `lng` DOUBLE NOT NULL,
    `lat` DOUBLE NOT NULL,
    `target_time` DATETIME NOT NULL,
    PRIMARY KEY (`target_id`, `target_time`),
    INDEX `idx_situation_lng_lat` (`lng`, `lat`),
    INDEX `idx_situation_time` (`target_time`),
    INDEX `idx_situation_type_time` (`target_type`, `target_time`)
) ENGINE=InnoDB
  DEFAULT CHARSET=utf8mb4
  COLLATE=utf8mb4_unicode_ci;
